"""Agent tools (plan 2.11) as plain methods, testable without an LLM; `server.py` exposes them over MCP.

Every data-returning tool stores an evidence record and returns its `evidence_id`. Scope checks: the run is
pinned to one scope (normally an app); tools only accept apps inside it, PromQL must select the run's
namespace, kubectl is pinned to it. Rejections raise `ToolError` (the message goes back to the agent) and
are audited.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.config import Config, parse_duration
from deploy_impact.discovery.profiles import ProfileStore
from deploy_impact.events.collector import KEEP_REASONS
from deploy_impact.events.source import EventSource
from deploy_impact.metrics.source import MetricsError, RangeSource
from deploy_impact.playbooks import PlaybookError, resolve
from deploy_impact.sandbox.runner import SandboxEnv, SandboxLimits, SandboxResult, run_script
from deploy_impact.scheduler.versions import timeline
from deploy_impact.scope import Scope
from deploy_impact.store.db import Job
from deploy_impact.tools.evidence import EvidenceRecorder
from deploy_impact.tools.findings import FindingsIn
from deploy_impact.tools.kube import InspectorUnavailable, KubeReader, NodeInspector
from deploy_impact.tools.kubectl import KubectlRejected, KubectlResult, check_args, redact, redact_obj
from deploy_impact.tools.promql_guard import PromQLRejected, check_range, check_scope, has_value_literals
from deploy_impact.vcs.gitrefs import GitProvider, check_ref

log = logging.getLogger(__name__)
SUBMITTED = "submitted_findings.json"
CHART_POINTS_MAX_SERIES = 20
NOTE_MAX_CHARS = 2000
SANDBOX_STDOUT_CHARS = 4000
SANDBOX_STDERR_CHARS = 2000
AUTO_STEP_POINTS = 250  # default step = range / this, so an unspecified step gives a readable series
SECONDS_PER_DAY = 86400.0  # matplotlib date numbers: days since its default 1970 epoch
APP_EVENT_REASONS = sorted(KEEP_REASONS)


class ToolError(Exception):
    """A tool refused or failed; the message is returned to the agent as the tool result."""


class DeployJobs(Protocol):
    def deploy_jobs(self, scope: Scope, limit: int = 50) -> list[Job]: ...


KubectlRunner = Callable[[list[str]], KubectlResult]
GitFactory = Callable[[str | None], GitProvider | None]


@dataclass
class ToolContext:
    """Everything a run's tools need. Built once per investigation run.

    Attributes:
        retention_s: Prometheus retention (D5) used to cap ranges; None if unknown.
        now: evaluation time of the run (fixed in tests).
    """

    cfg: Config
    scope: Scope
    recorder: EvidenceRecorder
    artifacts: ArtifactStore
    profiles: ProfileStore
    metrics: RangeSource
    events: EventSource
    kube: KubeReader
    store: DeployJobs
    kubectl: KubectlRunner
    git: GitFactory
    retention_s: int | None
    inspector: NodeInspector | None = None
    sandbox: SandboxEnv | None = None  # None: scripts and playbooks are unavailable in this environment
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


def _parse_time(v: str | None, now: datetime, default: datetime | None = None) -> datetime:
    """ISO-8601 or `now` / `now-<duration>`; None → `default` (or now)."""
    if not v:
        return default or now
    if v.startswith("now"):
        rest = v[3:].strip()
        if not rest:
            return now
        if not rest.startswith("-"):
            raise ToolError(f"relative time must look like now-1h, got {v!r}")
        return now - timedelta(seconds=parse_duration(rest[1:].strip()))
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise ToolError(f"bad time {v!r}: use ISO-8601 or now-<duration>") from e
    return t if t.tzinfo else t.replace(tzinfo=UTC)


class ToolBox:
    """The agent's tools for one run (see module docstring)."""

    def __init__(self, ctx: ToolContext):
        self.ctx = ctx
        self.submitted: FindingsIn | None = None
        self._charts = 0
        self._scripts = 0

    # --- scope ---
    def _app_scope(self, app: str | None) -> Scope:
        s = self.ctx.scope
        if app is None:
            if s.app is None:
                raise ToolError("this run is not scoped to one app; pass app")
            return s
        try:
            target = Scope(cluster=s.cluster, namespace=s.namespace, app=app)
        except ValueError as e:
            raise ToolError(str(e)) from e
        if not s.contains(target):
            raise ToolError(f"app {app} is outside this run's scope {s}")
        return target

    def _reject(self, tool: str, params: dict[str, Any], reason: str) -> ToolError:
        self.ctx.recorder.audit(f"{tool}_rejected", {"params": params, "reason": reason})
        return ToolError(reason)

    # --- profiles ---
    def get_environment_profile(self) -> dict[str, Any]:
        ref = f"{self.ctx.scope.cluster}/environment.json"
        try:
            prof = self.ctx.profiles.read(ref)
        except FileNotFoundError as e:
            raise ToolError("no environment profile yet (discovery has not run)") from e
        ev = self.ctx.recorder.record("environment_profile", {}, prof)
        return {"evidence_id": ev.id, "profile": prof}

    def get_app_profile(self, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        try:
            prof = self.ctx.profiles.read(
                str((self.ctx.profiles.app_dir(s) / "app.json").relative_to(self.ctx.profiles.root))
            )
        except FileNotFoundError as e:
            raise ToolError(f"no profile for {s} yet") from e
        ev = self.ctx.recorder.record("app_profile", {"app": s.app}, prof)
        return {"evidence_id": ev.id, "profile": prof}

    def get_app_notes(self, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        p = self.ctx.profiles.app_dir(s) / "notes.md"
        text = p.read_text() if p.exists() else ""
        # Notes may hold what an agent wrote earlier: readable, but never a source for numbers.
        ev = self.ctx.recorder.record("app_notes", {"app": s.app}, {"notes": text}, citable=False)
        return {"evidence_id": ev.id, "notes": text}

    def list_apps(self, namespace: str | None = None) -> dict[str, Any]:
        root = self.ctx.profiles.root / self.ctx.scope.cluster
        apps = []
        if root.is_dir():
            for ns_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
                if namespace and ns_dir.name != namespace:
                    continue
                apps += [
                    {"namespace": ns_dir.name, "app": a.name} for a in sorted(ns_dir.iterdir()) if a.is_dir()
                ]
        ev = self.ctx.recorder.record("list_apps", {"namespace": namespace}, apps, numbers=[])
        return {"evidence_id": ev.id, "apps": apps}

    # --- metrics ---
    def promql_query(
        self,
        query: str,
        start: str | None = None,
        end: str | None = None,
        step: str | None = None,
        cluster_wide: bool = False,
    ) -> dict[str, Any]:
        """Range query (plan 2.11): namespace-scoped, range ≤ retention, ≤ promql_max_points per series."""
        inv = self.ctx.cfg.investigations
        params = {"query": query, "start": start, "end": end, "step": step, "cluster_wide": cluster_wide}
        now = self.ctx.now()
        t_end = _parse_time(end, now)
        t_start = _parse_time(start, now, t_end - timedelta(seconds=parse_duration(inv.promql_default_range)))
        try:
            span = (t_end - t_start).total_seconds()
            step_s = (
                parse_duration(step)
                if step
                else max(inv.promql_min_step_s, int(span // AUTO_STEP_POINTS) or 1)
            )
            check_scope(query, self.ctx.scope.namespace, cluster_wide, inv.cluster_wide_metric_prefixes)
            check_range(t_start, t_end, step_s, self.ctx.retention_s, inv.promql_max_points)
        except (PromQLRejected, ValueError) as e:
            raise self._reject("promql_query", params, str(e)) from e
        try:
            res = self.ctx.metrics.query_range(query, t_start, t_end, step_s)
        except MetricsError as e:
            raise ToolError(f"prometheus error: {e}") from e
        series = [{"labels": r.labels, "points": r.points} for r in res]
        summary: list[dict[str, Any]] = []
        for r in res:
            vals = [v for _, v in r.points]
            if vals:
                summary.append(
                    {
                        "labels": r.labels,
                        "first": vals[0],
                        "last": vals[-1],
                        "min": min(vals),
                        "max": max(vals),
                        "mean": sum(vals) / len(vals),
                        "points": len(vals),
                    }
                )
        result = {
            "start": t_start.isoformat(),
            "end": t_end.isoformat(),
            "step_s": step_s,
            "series": series,
            "summary": summary,
        }
        # The agent sees per-series summaries, so only those are citable (not every one of up to 11k points).
        numbers = [float(x[k]) for x in summary for k in ("first", "last", "min", "max", "mean")]
        ev = self.ctx.recorder.record(
            "promql_range", params, result, numbers=numbers, citable=not has_value_literals(query)
        )
        # The agent sees the summary, not every point (the chart tool reads full series from evidence).
        return {"evidence_id": ev.id, "start": result["start"], "end": result["end"], "step_s": step_s,
                "series": summary, "series_count": len(series)}  # fmt: skip

    # --- kubernetes ---
    def get_rollout_history(self, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        assert s.namespace is not None and s.app is not None  # _app_scope returns an app scope
        jobs = self.ctx.store.deploy_jobs(s)
        versions = [
            {
                "image": v.image,
                "since": v.since.isoformat() if v.since else None,
                "until": v.until.isoformat() if v.until else None,
                "review_job": v.job_id,
                "state": v.state,
                "verdict": v.verdict,
                "superseded_early": v.early_superseded,
            }
            for v in timeline(jobs)
        ]
        try:
            rs = self.ctx.kube.rollout_history(s.namespace, s.app)
        except Exception as e:  # API errors are shown to the agent and do not end the run
            log.warning("rollout_history %s failed: %s", s, e)
            rs = []
            versions_note = f"kubernetes read failed: {e}"
        else:
            versions_note = ""
        result = {"versions": versions, "replicasets": rs, "note": versions_note}
        ev = self.ctx.recorder.record("rollout_history", {"app": s.app}, result)
        return {"evidence_id": ev.id, **result}

    def get_pod_status(self, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        assert s.namespace is not None and s.app is not None
        try:
            pods = self.ctx.kube.pod_status(s.namespace, s.app)
        except Exception as e:
            raise ToolError(f"kubernetes read failed: {e}") from e
        ev = self.ctx.recorder.record("pod_status", {"app": s.app}, pods)
        return {"evidence_id": ev.id, "pods": pods}

    def get_k8s_events(self, app: str | None = None, since: str = "now-1h") -> dict[str, Any]:
        s = self._app_scope(app)
        now = self.ctx.now()
        start = _parse_time(since, now)
        evs = [e.as_row() for e in self.ctx.events.events(s, start, now, APP_EVENT_REASONS)]
        ev = self.ctx.recorder.record(
            "k8s_events", {"app": s.app, "since": since, "source": self.ctx.events.name}, evs
        )
        return {"evidence_id": ev.id, "source": self.ctx.events.name, "events": evs}

    def kubectl(self, command: str) -> dict[str, Any]:
        """Read-only kubectl with the agent identity, pinned to the run's namespace (plan 2.16)."""
        params = {"command": command}
        try:
            args = check_args(command, self.ctx.scope.namespace)
        except KubectlRejected as e:
            raise self._reject("kubectl", params, str(e)) from e
        res = self.ctx.kubectl(args)
        self.ctx.recorder.audit(
            "kubectl",
            {
                "argv": res.argv,
                "identity": "deploy-impact-agent",
                "exit_code": res.exit_code,
                "duration_s": round(res.duration_s, 3),
                "truncated": res.truncated,
            },  # fmt: skip
        )
        ev = self.ctx.recorder.record("kubectl", params, {"exit_code": res.exit_code, "output": res.output})
        return {
            "evidence_id": ev.id,
            "exit_code": res.exit_code,
            "output": res.output,
            "truncated": res.truncated,
        }

    def node_inspect(
        self,
        node: str,
        command: str,
        pid: str | None = None,
        pod_uid: str | None = None,
        top: int | None = None,
        by: str | None = None,
        lines: int | None = None,
        grep: str | None = None,
    ) -> dict[str, Any]:
        """Fixed read-only node commands via the inspector (plan 2.16). Only nodes running this app's pods."""
        params: dict[str, Any] = {"node": node, "command": command}
        args = {k: str(v) for k, v in
                {"pid": pid, "pod_uid": pod_uid, "top": top, "by": by, "lines": lines, "grep": grep}.items()
                if v is not None}  # fmt: skip
        params.update(args)
        if self.ctx.inspector is None:
            raise ToolError("node inspector is not deployed in this environment")
        s = self.ctx.scope
        pods = self.ctx.kube.pod_status(s.namespace, s.app) if s.app is not None and s.namespace else []
        if s.app is not None:
            nodes = {p.get("node") for p in pods}
            if node not in nodes:
                raise self._reject(
                    "node_inspect",
                    params,
                    f"node {node} runs no pod of {s}; nodes: {sorted(n for n in nodes if n)}",
                )
        if pod_uid is not None and pod_uid not in {p.get("uid") for p in pods if p.get("node") == node}:
            # another tenant's cgroup is out of scope even on a shared node
            raise self._reject("node_inspect", params, f"pod {pod_uid} is not a pod of {s} on {node}")
        try:
            body = self.ctx.inspector.inspect(node, command, args)
        except InspectorUnavailable as e:
            self.ctx.recorder.audit("node_inspect", {"params": params, "error": str(e)})
            raise ToolError(str(e)) from e
        result = redact_obj(body.get("result", {}))  # process cmdlines and logs may carry secrets
        self.ctx.recorder.audit("node_inspect", {"params": params, "identity": "node-inspector", "ok": True})
        ev = self.ctx.recorder.record("node_inspect", params, result)
        return {"evidence_id": ev.id, "node": node, "command": command, "result": result}

    # --- playbooks and scripts (plan 2.11 sandbox) ---
    def _limits(self) -> SandboxLimits:
        inv = self.ctx.cfg.investigations
        return SandboxLimits(wall_s=inv.sandbox_wall_s, cpu_s=inv.sandbox_cpu_s, memory_mib=inv.sandbox_memory_mib,
                             output_bytes=inv.tool_max_output_bytes)  # fmt: skip

    def _sandbox_result(self, kind: str, params: dict[str, Any], r: SandboxResult) -> dict[str, Any]:
        self.ctx.recorder.audit(kind, {"params": params, "exit_code": r.exit_code, "killed": r.killed,
                                       "violations": r.violations, "duration_s": round(r.duration_s, 3),
                                       "stderr_tail": redact(r.stderr[-SANDBOX_STDERR_CHARS:])})  # fmt: skip
        if not r.ok:
            reason = r.killed or "; ".join(r.violations) or (r.stderr.strip().splitlines() or ["failed"])[-1]
            raise ToolError(f"{kind} failed: {redact(reason)}")
        result = redact_obj(r.result)  # scripts can read pod specs (env values)
        # Ad-hoc scripts are the agent's own code: their output cannot back numbers (emit(4321) would launder).
        ev = self.ctx.recorder.record(kind, params, result, citable=kind != "adhoc_script")
        return {"evidence_id": ev.id, "result": result, "stdout": redact(r.stdout[-SANDBOX_STDOUT_CHARS:])}

    def list_playbooks(self) -> dict[str, Any]:
        pbs = resolve(Path(self.ctx.cfg.investigations.playbooks_root), self.ctx.scope)
        rows = [{"name": p.name, "description": p.description, "inputs": p.inputs, "scope": p.scope,
                 "tags": p.tags, "version": p.version, "approved_by": p.approved_by} for p in pbs.values()]  # fmt: skip
        return {"playbooks": sorted(rows, key=lambda r: str(r["name"]))}

    def run_playbook(self, name: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        params = {"name": name, "inputs": inputs or {}}
        if self.ctx.sandbox is None:
            raise ToolError("the sandbox is not available in this environment")
        pb = resolve(Path(self.ctx.cfg.investigations.playbooks_root), self.ctx.scope).get(name)
        if pb is None:
            raise self._reject("run_playbook", params, f"unknown playbook {name}; see list_playbooks")
        try:
            ins = pb.check_inputs(inputs or {})
        except PlaybookError as e:
            raise self._reject("run_playbook", params, str(e)) from e
        r = run_script(pb.code(), ins, self.ctx.sandbox, self._limits())
        return self._sandbox_result("playbook", params | {"version": pb.version}, r)

    def run_adhoc_script(self, code: str, purpose: str) -> dict[str, Any]:
        """Python using only the sandbox SDK; saved under the investigation's scripts/ before it runs."""
        if not self.ctx.cfg.investigations.allow_adhoc_scripts:
            raise ToolError("ad-hoc scripts are disabled (investigations.allow_adhoc_scripts)")
        if self.ctx.sandbox is None:
            raise ToolError("the sandbox is not available in this environment")
        rec = self.ctx.recorder
        self._scripts += 1
        slug = "".join(c if c.isalnum() else "_" for c in purpose.lower())[:40].strip("_") or "script"
        ref = rec.artifacts.write_text(rec.scope, "investigations", rec.job_id, f"scripts/{self._scripts:02d}_{slug}.py",
                                       f"# purpose: {purpose}\n{code}")  # fmt: skip
        r = run_script(code, {}, self.ctx.sandbox, self._limits())
        return self._sandbox_result("adhoc_script", {"purpose": purpose, "script": ref}, r)

    def propose_playbook(self, name: str, code: str, manifest: dict[str, Any]) -> dict[str, Any]:
        """Stores a proposal for human review. No playbook repository is connected, so no PR is opened."""
        rec = self.ctx.recorder
        safe = "".join(c if c.isalnum() or c == "-" else "-" for c in name.lower())[:60]
        man = manifest | {"name": safe, "author": "agent", "approved_by": "", "proposed_by_job": rec.job_id}
        rec.artifacts.write_text(rec.scope, "investigations", rec.job_id, f"proposals/{safe}/run.py", code)
        ref = rec.artifacts.write_json(
            rec.scope, "investigations", rec.job_id, f"proposals/{safe}/playbook.json", man
        )
        rec.audit("propose_playbook", {"name": safe, "ref": ref})
        return {"proposed": safe, "ref": ref, "note": "saved for human review; nothing was merged or opened"}

    # --- code ---
    def _git(self, s: Scope) -> GitProvider:
        repo = None
        with contextlib.suppress(FileNotFoundError):  # no profile yet: fall back to the configured repo
            repo = self.ctx.profiles.read(
                str((self.ctx.profiles.app_dir(s) / "app.json").relative_to(self.ctx.profiles.root))
            ).get("repo")
        prov = self.ctx.git(repo)
        if prov is None:
            raise ToolError("no git provider configured for this app")
        return prov

    def git_compare(self, from_sha: str, to_sha: str, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        params = {"app": s.app, "from_sha": from_sha, "to_sha": to_sha}
        try:
            check_ref(from_sha)
            check_ref(to_sha)
        except ValueError as e:
            raise self._reject("git_compare", params, str(e)) from e
        try:
            d = self._git(s).compare(from_sha, to_sha)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"git compare failed: {e}") from e
        d["files"] = (d.get("files") or [])[: self.ctx.cfg.investigations.git_max_files]
        ev = self.ctx.recorder.record("git_compare", params, d, numbers=[])
        return {"evidence_id": ev.id, **d}

    def git_read_file(self, sha: str, path: str, app: str | None = None) -> dict[str, Any]:
        s = self._app_scope(app)
        params = {"app": s.app, "sha": sha, "path": path}
        try:
            check_ref(sha, path)
        except ValueError as e:
            raise self._reject("git_read_file", params, str(e)) from e
        try:
            text = self._git(s).read_file(sha, path, self.ctx.cfg.investigations.git_max_file_bytes)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"git read failed: {e}") from e
        text = redact(text)
        ev = self.ctx.recorder.record("git_file", params, {"content": text}, numbers=[])
        return {"evidence_id": ev.id, "content": text}

    def kfuse_link(self, signal: str, start: str, end: str, app: str | None = None) -> dict[str, Any]:
        """Kfuse trace/log URL for the app and window. URL shape is an assumption until a real tenant is
        available (decision 0029)."""
        s = self._app_scope(app)
        base = self.ctx.cfg.events.kfuse_url.rstrip("/")
        if not base:
            raise ToolError("Kfuse is not configured in this environment")
        if signal not in {"traces", "logs"}:
            raise ToolError("signal must be traces or logs")
        now = self.ctx.now()
        q = urlencode(
            {"namespace": s.namespace, "service": s.app,
             "start": int(_parse_time(start, now).timestamp()), "end": int(_parse_time(end, now).timestamp())}
        )  # fmt: skip
        url = f"{base}/{'apm/traces' if signal == 'traces' else 'logs'}?{q}"
        ev = self.ctx.recorder.record(
            "kfuse_link", {"signal": signal, "start": start, "end": end}, {"url": url}, numbers=[]
        )
        return {"evidence_id": ev.id, "url": url}

    # --- charts / notes / findings ---
    def render_chart(
        self, evidence_ids: list[str], title: str, markers: list[dict[str, str]] | None = None
    ) -> dict[str, Any]:
        """PNG from recorded promql_query results; markers = [{"at": iso, "label": "v2.0.0"}]."""
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt

        rec = self.ctx.recorder
        fig, ax = plt.subplots(figsize=(10, 4), dpi=100)
        drawn = 0
        for eid in evidence_ids:
            refs = rec.artifacts.list(rec.scope, "investigations", f"{rec.job_id}/evidence")
            ref = next((r for r in refs if r.endswith(f"/{eid}.result.json")), None)
            if ref is None:
                plt.close(fig)
                raise ToolError(f"unknown evidence id {eid}")
            data = json.loads(rec.artifacts.read_bytes(ref))
            if "series" not in data:
                plt.close(fig)
                raise ToolError(f"{eid} is not a promql_query result")
            for srs in data["series"][:CHART_POINTS_MAX_SERIES]:
                pts = srs["points"]
                label = ",".join(f"{k}={v}" for k, v in sorted(srs["labels"].items()) if k != "__name__")[:60]
                ax.plot(
                    [t / SECONDS_PER_DAY for t, _ in pts],
                    [v for _, v in pts],
                    label=label or eid,
                )
                drawn += 1
        for m in markers or []:
            try:
                at = _parse_time(m["at"], self.ctx.now())
            except KeyError as e:
                plt.close(fig)
                raise ToolError("markers need an 'at' time") from e
            x = at.timestamp() / SECONDS_PER_DAY
            ax.axvline(x, color="grey", linestyle="--", linewidth=1)
            ax.annotate(m.get("label", ""), (x, 1), xycoords=("data", "axes fraction"), rotation=90,
                        va="top", ha="right", fontsize=8)  # fmt: skip
        ax.set_title(title[:120])
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))  # type: ignore[no-untyped-call]  # matplotlib stub gap
        if drawn and drawn <= CHART_POINTS_MAX_SERIES:
            ax.legend(fontsize=7, loc="upper left")
        buf = io.BytesIO()
        fig.tight_layout()
        fig.savefig(buf, format="png")
        plt.close(fig)
        self._charts += 1
        ref = rec.artifacts.write_bytes(
            rec.scope, "investigations", rec.job_id, f"charts/{self._charts:02d}.png", buf.getvalue()
        )
        ev = rec.record(
            "chart",
            {"evidence_ids": evidence_ids, "title": title, "markers": markers},
            {"chart": ref},
            numbers=[],
        )
        return {"evidence_id": ev.id, "chart": ref, "series_drawn": drawn}

    def save_note(self, text: str) -> dict[str, Any]:
        """Append to the app's notes.md, marked agent-written with job id and date."""
        s = self._app_scope(None)
        p = self.ctx.profiles.app_dir(s) / "notes.md"
        if not p.exists():
            raise ToolError(f"no notes file for {s} yet (discovery has not profiled it)")
        entry = redact(text.strip())[:NOTE_MAX_CHARS]
        stamp = self.ctx.now().strftime("%Y-%m-%d")
        with p.open("a") as f:
            f.write(f"\n- _agent-written ({self.ctx.recorder.job_id}, {stamp})_: {entry}\n")
        self.ctx.recorder.audit("save_note", {"text": entry})
        return {"saved": True}

    def submit_findings(self, findings: dict[str, Any]) -> dict[str, Any]:
        """Ends the run. Shape is checked now; numbers and URLs are validated after the run."""
        try:
            sub = FindingsIn.model_validate(findings)
        except ValueError as e:
            raise ToolError(f"findings do not match the contract: {e}") from e
        self.submitted = sub
        rec = self.ctx.recorder
        rec.artifacts.write_json(rec.scope, "investigations", rec.job_id, SUBMITTED,
                                 {"run_id": rec.run_id, **sub.model_dump(mode="json")})  # fmt: skip
        return {"accepted": True, "note": "findings recorded; numbers are checked against your evidence"}
