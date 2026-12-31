"""Investigation jobs: accepted flag → queued job → one agent run → validated findings → publish.

States: `queued → running → published | no_findings | rejected | failed | budget_exceeded`.
- budgets: per-run (runner max turns / max USD), concurrency (`max_concurrent` running), daily USD per
  cluster; the hourly cap is applied earlier by the FlagDispatcher. Over budget → `budget_exceeded`, only the
  deterministic verdict stands.
- `rejected`: the agent identity failed its read-only self-check, so no agent may run.
- `failed`: the runner errored and nothing was submitted (retried up to `MAX_ATTEMPTS` with a new run id).
"""

from __future__ import annotations

import json
import logging
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.config import Config, parse_duration
from deploy_impact.detector.flags import Flag
from deploy_impact.harness.brief import build_brief, prompt_version
from deploy_impact.harness.runner import AgentRunner, RunResult
from deploy_impact.scope import Scope
from deploy_impact.slack.poster import SlackPostError, channel_override, post, poster_enabled
from deploy_impact.slack.threads import feedback_of, record_message
from deploy_impact.store.db import Job, Store
from deploy_impact.tools.evidence import load_evidence
from deploy_impact.tools.findings import FindingsIn, ValidatedFindings, brief_backing, validate_findings
from deploy_impact.tools.selfcheck import SelfCheckResult
from deploy_impact.tools.server import RunSpec
from deploy_impact.tools.toolbox import SUBMITTED

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE_MARGIN = timedelta(minutes=2)
SELFCHECK_TTL = timedelta(hours=1)


@dataclass
class Endpoints:
    """Where the tool server connects (written into each run file)."""

    database_url: str
    prometheus_url: str
    config_path: str


Publish = Callable[[Job, ValidatedFindings | None, RunResult | None, list[str]], list[str]]


DEPLOY_TRIGGERS = {"deploy_regression", "batch_regression"}


def rollout_hold(store: Store, flag: Flag, now: datetime) -> datetime | None:
    """Until when a non-deploy flag waits because the app is mid-rollout, or None.

    While a deploy review has not produced its first checkpoint, the review is the better judge: the
    investigation is queued but only due once that checkpoint has run. Critical flags never wait.
    """
    sc = flag.scope
    if flag.trigger in DEPLOY_TRIGGERS or flag.severity == "critical" or not (sc.namespace and sc.app):
        return None
    holds = []
    for j in store.active_jobs_for(sc):
        if j.checkpoint_index != 0:
            continue
        if j.state == "observing" and j.next_run_at is not None:
            holds.append(j.next_run_at)
        elif j.state == "waiting_for_rollout":
            holds.append(now + timedelta(seconds=int(j.spec["checkpoints_s"][0])))
    return max(holds) if holds else None


def enqueue(store: Store, flag: Flag, flag_ref: str | None, now: datetime) -> Job | None:
    """FlagDispatcher.on_accept: one queued investigation per accepted flag (dedupe happened in the dispatcher)."""
    fp = flag.fingerprint
    hold = rollout_hold(store, flag, now)
    if hold is not None:
        log.info("flag %s (%s) waits for the rollout's first checkpoint until %s", fp, flag.scope, hold)
    return store.insert_job(
        type="investigation",
        dedupe_key=f"investigation:{fp}:{now.strftime('%Y%m%dT%H%M%S')}",
        state="queued",
        scope=flag.scope.model_dump(),
        cluster=flag.scope.cluster,
        namespace=flag.scope.namespace,
        app=flag.scope.app,
        deployment=flag.scope.app,
        source=flag.source,
        spec={"flag": flag.model_dump(mode="json"), "fingerprint": fp, "flag_ref": flag_ref,
              "timeline": [{"event": "flag", "at": now.isoformat(), "trigger": flag.trigger, "source": flag.source,
                            "severity": flag.severity, "summary": flag.summary}]
              + ([{"event": "held_for_rollout", "until": hold.isoformat()}] if hold else [])},
        next_run_at=hold or now,
    )  # fmt: skip


def attach_flag(store: Store, flag: Flag, now: datetime) -> str | None:
    """FlagDispatcher.on_dedupe: a deduped flag joins the open (or latest) investigation's timeline."""
    entry = {"event": "flag", "at": now.isoformat(), "trigger": flag.trigger, "source": flag.source,
             "severity": flag.severity, "summary": flag.summary, "deduped": True}  # fmt: skip
    return store.append_investigation_timeline(flag.scope, flag.fingerprint, entry)


class Investigator:
    """Runs queued investigations, one at a time per worker.

    Args:
        selfcheck: checks the agent identity (cached for SELFCHECK_TTL).
        publish: renders and delivers the result; returns the published refs.
    """

    def __init__(
        self,
        cfg: Config,
        store: Store,
        artifacts: ArtifactStore,
        runner: AgentRunner,
        endpoints: Endpoints,
        selfcheck: Callable[[], SelfCheckResult],
        publish: Publish,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.cfg, self.store, self.artifacts, self.runner = cfg, store, artifacts, runner
        self.endpoints, self.selfcheck, self.publish, self.now = endpoints, selfcheck, publish, now
        self._check: tuple[datetime, SelfCheckResult] | None = None

    def _identity_ok(self) -> SelfCheckResult:
        now = self.now()
        if self._check is None or now - self._check[0] > SELFCHECK_TTL or not self._check[1].ok:
            self._check = (now, self.selfcheck())
        return self._check[1]

    def run_once(self, owner: str) -> Job | None:
        inv = self.cfg.investigations
        lease = timedelta(seconds=parse_duration(inv.timeout)) + LEASE_MARGIN
        job = self.store.claim_investigation(owner, lease, self.now())
        if job is None:
            return None
        scope = Scope.model_validate(job.scope)
        if job.attempts > MAX_ATTEMPTS:  # claimed again after crashing runners took every attempt
            return self._finish(job, "failed", None, None, f"no result after {MAX_ATTEMPTS} attempts")
        running = self.store.running_investigations(Scope(cluster=scope.cluster), self.now())
        if running > inv.max_concurrent:
            log.info("investigation %s (%s) waits: %d running (max %d)", job.id, scope, running - 1,
                     inv.max_concurrent)  # fmt: skip
            # waiting for a slot is not an attempt
            return self._requeue(job, attempts=job.attempts - 1)
        day = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        spent = self.store.investigation_cost_since(Scope(cluster=scope.cluster), day)
        if spent >= inv.daily_budget_usd:
            return self._finish(
                job,
                "budget_exceeded",
                None,
                None,
                f"daily budget {inv.daily_budget_usd} USD used ({spent:.2f})",
            )
        check = self._identity_ok()
        if not check.ok:
            return self._finish(
                job, "rejected", None, None, "agent identity is not read-only: " + "; ".join(check.violations)
            )
        return self._run(job, scope)

    def _run(self, job: Job, scope: Scope) -> Job:
        flag = Flag.model_validate(job.spec["flag"])
        prompt = Path(self.cfg.harness.system_prompt).read_text()
        run_id = f"run-{uuid.uuid4().hex[:10]}"
        started = self.now()
        brief = build_brief(flag, job.id, prompt_version(prompt), links=job.spec.get("links") or {},
                            follow_up=self._follow_up_context(job, scope), feedback=self._feedback(job))  # fmt: skip
        self.artifacts.write_json(scope, "investigations", job.id, "brief.json", brief)
        spec = RunSpec(
            job_id=job.id,
            run_id=run_id,
            scope=scope,
            config_path=self.endpoints.config_path,
            database_url=self.endpoints.database_url,
            prometheus_url=self.endpoints.prometheus_url,
        )
        with tempfile.TemporaryDirectory(prefix="deploy-impact-run-") as tmp:
            run_file = Path(tmp) / "run.json"
            run_file.write_text(spec.model_dump_json())
            run_file.chmod(0o600)  # holds the database URL
            log.info("investigation %s (%s) run %s starting with %s", job.id, scope, run_id, self.runner.name)
            try:
                res = self.runner.run(brief, run_file)
            except (
                Exception
            ) as e:  # a runner crash is this run's failure (recorded, retried), not the worker's
                log.exception("investigation %s (%s) run %s: runner raised", job.id, scope, run_id)
                res = RunResult(transcript="", turns=0, error=f"runner raised {e!r}", runner=self.runner.name,
                                model=self.cfg.harness.model, cost_estimated=True,
                                cost_usd=self.cfg.investigations.max_budget_usd_per_run)  # fmt: skip
        tref = self.artifacts.write_text(
            scope, "investigations", job.id, f"transcript-{run_id}.jsonl", res.transcript
        )
        record = {k: v for k, v in asdict(res).items() if k != "transcript"} | {
            "run_id": run_id,
            "at": started.isoformat(),
            "prompt_version": brief["prompt_version"],
            "transcript": tref,
        }
        job = self.store.save(job, release=False, results=[*(job.results or []), record])
        submitted = self._submitted(scope, job.id, run_id)
        if submitted is None:
            if res.budget_exceeded:
                return self._finish(job, "budget_exceeded", None, res, res.error or "run budget exceeded")
            if job.attempts < MAX_ATTEMPTS and res.error:
                log.warning("investigation %s (%s) run %s failed (%s); will retry", job.id, scope, run_id,
                            res.error)  # fmt: skip
                return self._requeue(job)
            return self._finish(job, "failed", None, res, res.error or "agent did not call submit_findings")
        nums, links = brief_backing(brief)
        evidence = load_evidence(self.artifacts, scope, job.id, run_id)
        inv = self.cfg.investigations
        v = validate_findings(
            submitted, evidence, nums, links, inv.number_tolerance, inv.text_number_exempt_max_int
        )
        self.artifacts.write_json(scope, "investigations", job.id, "findings.json",
                                  v.model_dump(mode="json") | {"run_id": run_id})  # fmt: skip
        state = "published" if v.has_findings else "no_findings"
        return self._finish(job, state, v, res, None)

    def _requeue(self, job: Job, **changes: Any) -> Job:
        """Back to the queue, due again after the retry backoff."""
        due = self.now() + timedelta(seconds=self.cfg.investigations.retry_backoff_s)
        return self.store.save(job, state="queued", next_run_at=due, **changes)

    def _follow_up_context(self, job: Job, scope: Scope) -> dict[str, Any] | None:
        """Question + the previous investigation's validated findings (context for a follow-up run)."""
        fu = (job.spec or {}).get("follow_up")
        if not fu:
            return None
        parent = str(fu["parent_job_id"])
        ref = next((r for r in self.artifacts.list(scope, "investigations", parent) if r.endswith("/findings.json")),
                   None)  # fmt: skip
        prev = json.loads(self.artifacts.read_bytes(ref)) if ref else {}
        return {
            "question": fu["question"],
            "parent_job_id": parent,
            "previous_summary": prev.get("summary"),
            "previous_findings": [
                {"claim": f["claim"], "severity": f["severity"]} for f in prev.get("findings", [])
            ],
            "previous_next_steps": prev.get("next_steps", []),
        }

    def _feedback(self, job: Job) -> dict[str, Any] | None:
        """Vote counts on earlier investigations of this fingerprint (who voted is not passed on)."""
        fp = (job.spec or {}).get("fingerprint")
        return feedback_of(self.store, str(fp)) if fp else None

    def _submitted(self, scope: Scope, job_id: str, run_id: str) -> FindingsIn | None:
        ref = next(
            (r for r in self.artifacts.list(scope, "investigations", job_id) if r.endswith("/" + SUBMITTED)),
            None,
        )
        if ref is None:
            return None
        raw: dict[str, Any] = json.loads(self.artifacts.read_bytes(ref))
        if raw.pop("run_id", None) != run_id:
            return None  # left over from an earlier run of this job
        return FindingsIn.model_validate(raw)

    def _finish(
        self, job: Job, state: str, v: ValidatedFindings | None, res: RunResult | None, error: str | None
    ) -> Job:
        scope = Scope.model_validate(job.scope)
        charts = [
            r for r in self.artifacts.list(scope, "investigations", f"{job.id}/charts") if r.endswith(".png")
        ]
        job = self.store.save(
            job, state=state, verdict=state, error=error, finished_at=self.now(), next_run_at=None
        )
        try:
            refs = self.publish(job, v, res, charts)
        except (
            Exception
        ) as e:  # publishing must never lose the job's outcome: keep the state, record the error
            log.exception("investigation %s (%s): publish failed", job.id, scope)
            job = self.store.save(job, error="; ".join(x for x in (error, f"publish failed: {e!r}") if x))
            refs = []
        log.info("investigation %s (%s) → %s (%s) published %s", job.id, scope, state, error or "ok", refs)
        return job


def file_publisher(
    cfg: Config,
    artifacts: ArtifactStore,
    store: Store | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Publish:
    """Dev publisher: Block Kit JSON next to the investigation, plus a markdown copy via the file publisher.

    With a store, the message gets a Slack-style `ts` and its thread is recorded, so replies and reactions in
    that thread reach this investigation. A follow-up is rendered as a reply in its parent's thread. A real
    Slack poster would record the `ts` returned by chat.postMessage instead of a generated one.
    """
    from deploy_impact.publish.blockkit import ANSWERED_STATES, render
    from deploy_impact.publish.publishers import make_publishers

    def publish(job: Job, v: ValidatedFindings | None, run: RunResult | None, charts: list[str]) -> list[str]:
        scope = Scope.model_validate(job.scope)
        # app annotation (in the app profile) → namespace default → cluster default
        profile = Path(cfg.artifacts.profiles_root).joinpath(*scope.path_parts(), "app.json")
        app_channel = json.loads(profile.read_text()).get("slack_channel") if profile.exists() else None
        channel = str(
            app_channel
            or cfg.defaults.namespace_slack_channels.get(scope.namespace or "")
            or cfg.defaults.slack_channel
        )
        thread = dict((job.spec or {}).get("slack") or {})
        channel = thread.get("channel", channel)
        channel = channel_override(cfg) or channel
        msg = render(job, v, run, charts, channel, thread_ts=thread.get("thread_ts"))
        if store is not None:
            if poster_enabled(cfg):  # a real post: Slack's channel id and ts are what replies refer to
                try:
                    channel, msg["ts"] = post(cfg, msg)
                except (
                    SlackPostError
                ) as e:  # keep the rendered message as an artifact, then report the failure
                    artifacts.write_json(
                        scope, "investigations", job.id, "slack_message.json", msg | {"error": str(e)}
                    )
                    raise
                msg["channel"], msg["posted"] = channel, True
            else:
                msg["ts"] = f"{now().timestamp():.6f}"
            # reactions on this message → this job; replies in its thread continue from this job
            record_message(store, job, channel, msg["ts"], thread.get("thread_ts"),
                           answered=job.state in ANSWERED_STATES)  # fmt: skip
            if not thread.get("thread_ts"):
                job = store.merge_spec(job.id, {"slack": {"channel": channel, "thread_ts": msg["ts"]}})
        refs = [artifacts.write_json(scope, "investigations", job.id, "slack_message.json", msg)]
        lines = [f"# {msg['text']}", ""]
        if v is not None:
            lines += [v.summary, ""] + [f"- **{f.severity}** {f.claim}" for f in v.findings]
            lines += [""] + [f"- next: {s}" for s in v.next_steps]
        if job.error:
            lines += ["", f"_{job.error}_"]
        for pub in make_publishers(cfg, ["file"]):
            ref = pub.publish(f"investigation {scope} {job.state}", "\n".join(lines), {"job_id": job.id})
            if ref:
                refs.append(ref)
        return refs

    return publish
