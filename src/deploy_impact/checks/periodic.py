"""Periodic health report checks, including right-sizing and cost."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any, NotRequired, Protocol, TypedDict

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.config import Config, fmt_duration, parse_duration
from deploy_impact.detector.dispatch import digest_key
from deploy_impact.detector.rightsizing import RollingWindow, rolling_window
from deploy_impact.events.source import CollectorEventSource, EventSource
from deploy_impact.metrics import queries as Q
from deploy_impact.metrics.source import MetricsSource, Sample
from deploy_impact.scope import Scope

MIB = 2**20
HOURS_PER_MONTH = 730

DepKey = tuple[str, str]
Usage = dict[str, dict[DepKey, float]]
Row = dict[str, Any]  # one table row of the report JSON
Section = dict[str, Any]  # one report section (JSON blob)


class _Ctx(TypedDict):
    sel: str
    namespaces: list[str]
    window_s: int
    now: datetime
    start: datetime
    _usage: NotRequired[Usage]


class ReportStore(Protocol):
    def deploy_verdicts_between(
        self, scope: Scope, start: datetime, end: datetime
    ) -> list[dict[str, Any]]: ...
    def events_between(
        self, scope: Scope, start: datetime, end: datetime, reasons: list[str]
    ) -> list[dict[str, Any]]: ...
    def current_version_since(self, scope: Scope) -> datetime | None: ...
    def deploy_jobs(self, scope: Scope, limit: int = 50) -> list[Any]: ...
    def investigations_between(
        self, scope: Scope, start: datetime, end: datetime
    ) -> list[dict[str, Any]]: ...


def _key(s: Sample) -> DepKey:
    return s.labels.get("namespace", ""), s.labels.get("deployment", "")


class PeriodicReporter:
    def __init__(
        self,
        cfg: Config,
        metrics: MetricsSource,
        store: ReportStore | None,
        events: EventSource | None = None,
        artifacts: ArtifactStore | None = None,
    ):
        self.cfg, self.m, self.store, self.artifacts = cfg, metrics, store, artifacts
        self.events: EventSource | None = events or (CollectorEventSource(store) if store else None)
        # Report rows are already limited to the report's namespaces by the PromQL selector; store lookups are
        # cluster-scoped and only joined onto those rows.
        self._cluster = Scope(cluster=cfg.cluster)
        self.step, self.rate_w = cfg.metrics.step, cfg.metrics.rate_window
        self.series = Q.series_for(cfg.metrics.series == "recorded", self.rate_w)

    def _by_dep(self, promql: str, at: datetime) -> dict[DepKey, float]:
        return {_key(s): s.value for s in self.m.query(promql, at)}

    def run(
        self,
        name: str,
        namespaces: list[str],
        window_s: int,
        now: datetime,
        checks: list[str] | None = None,
        focus: str | None = None,
    ) -> dict[str, Any]:
        checks = checks or [
            "utilization_vs_requests",
            "growth_trend",
            "storage_fill_forecast",
            "restarts_oom",
            "deploy_verdicts_summary",
            "top_waste",
        ]
        sel = Q.ns_selector(namespaces, self.cfg.exclude_namespaces)
        start = now - timedelta(seconds=window_s)
        ctx: _Ctx = {"sel": sel, "namespaces": namespaces, "window_s": window_s, "now": now, "start": start}
        sections: list[Section] = []
        for c in checks:
            fn = getattr(self, f"check_{c}")
            sections.append(fn(ctx))
        notes: list[str] = []
        if self.cfg.cost.placeholder and any(
            c in checks for c in ("top_waste", "cost_waste", "right_sizing")
        ):
            notes.append(
                f"Cost figures use placeholder rates ({self.cfg.cost.usd_per_vcpu_hour} USD/vCPU-h, "
                f"{self.cfg.cost.usd_per_gb_hour} USD/GB-h) until real rates are configured."
            )
        return {
            "kind": "periodic_report",
            "name": name,
            "scope": {"namespaces": namespaces, "exclude": self.cfg.exclude_namespaces},
            "scope_text": "namespaces " + ", ".join(namespaces),
            "window": fmt_duration(window_s),
            "window_start": start.isoformat(),
            "generated_at": now.isoformat(),
            "focus": focus,
            "sections": sections,
            "notes": notes,
        }

    # ---------- shared data ----------

    def _usage(self, ctx: _Ctx) -> Usage:
        if "_usage" in ctx:
            return ctx["_usage"]
        u = self._usage_for(ctx["sel"], ctx["window_s"], ctx["now"])
        ctx["_usage"] = u
        return u

    def _usage_for(self, sel: str, w: int, now: datetime) -> Usage:
        q = self.cfg.right_sizing.request_quantile
        u: Usage = {
            "cpu_avg": self._by_dep(Q.dep_cpu_usage_avg(sel, w, self.step, self.series), now),
            "cpu_p95": self._by_dep(Q.dep_cpu_usage_quantile(sel, w, self.step, self.series, q), now),
            "mem_avg": self._by_dep(Q.dep_mem_usage_avg(sel, w, self.step, self.series), now),
            "mem_p95": self._by_dep(Q.dep_mem_usage_quantile(sel, w, self.step, q, self.series), now),
            "cpu_req": self._by_dep(Q.dep_requests(sel, "cpu", w, self.step), now),
            "mem_req": self._by_dep(Q.dep_requests(sel, "memory", w, self.step), now),
        }
        return u

    # ---------- checks ----------

    def check_utilization_vs_requests(self, ctx: _Ctx) -> Section:
        u = self._usage(ctx)
        rows: list[Row] = []
        for k in sorted(set(u["cpu_req"]) | set(u["mem_req"])):
            cr, mr = u["cpu_req"].get(k), u["mem_req"].get(k)
            ca, ma = u["cpu_avg"].get(k), u["mem_avg"].get(k)
            rows.append(
                {
                    "deployment": f"{k[0]}/{k[1]}",
                    "cpu_used": round(ca, 4) if ca is not None else None,
                    "cpu_requested": round(cr, 4) if cr is not None else None,
                    "cpu_util_pct": round(100 * ca / cr, 1) if ca is not None and cr else None,
                    "mem_used_mib": round(ma / MIB, 1) if ma is not None else None,
                    "mem_requested_mib": round(mr / MIB, 1) if mr is not None else None,
                    "mem_util_pct": round(100 * ma / mr, 1) if ma is not None and mr else None,
                }
            )
        rows.sort(key=lambda r: (r["cpu_util_pct"] is None, r["cpu_util_pct"] or 0))
        return {
            "id": "utilization_vs_requests",
            "title": "Utilization vs requests (window average, all replicas)",
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "cpu_used", "title": "CPU used", "unit": "cores"},
                {"key": "cpu_requested", "title": "CPU requested", "unit": "cores"},
                {"key": "cpu_util_pct", "title": "CPU util", "unit": "%"},
                {"key": "mem_used_mib", "title": "Mem used", "unit": "MiB"},
                {"key": "mem_requested_mib", "title": "Mem requested", "unit": "MiB"},
                {"key": "mem_util_pct", "title": "Mem util", "unit": "%"},
            ],
            "rows": rows,
        }

    def check_growth_trend(self, ctx: _Ctx) -> Section:
        """This window vs the previous window of equal length."""
        sel, w, now = ctx["sel"], ctx["window_s"], ctx["now"]
        prev = now - timedelta(seconds=w)
        cur_cpu = self._usage(ctx)["cpu_avg"]
        cur_mem = self._usage(ctx)["mem_avg"]
        prev_cpu = self._by_dep(Q.dep_cpu_usage_avg(sel, w, self.step, self.series), prev)
        prev_mem = self._by_dep(Q.dep_mem_usage_avg(sel, w, self.step, self.series), prev)
        rows: list[Row] = []
        for k in sorted(set(cur_cpu) | set(cur_mem)):

            def g(cur: float | None, old: float | None) -> float | None:
                return round(100 * (cur - old) / old, 1) if cur is not None and old else None

            rows.append(
                {
                    "deployment": f"{k[0]}/{k[1]}",
                    "cpu_growth_pct": g(cur_cpu.get(k), prev_cpu.get(k)),
                    "mem_growth_pct": g(cur_mem.get(k), prev_mem.get(k)),
                }
            )
        rows = [r for r in rows if r["cpu_growth_pct"] is not None or r["mem_growth_pct"] is not None]
        rows.sort(key=lambda r: -max(abs(r["cpu_growth_pct"] or 0), abs(r["mem_growth_pct"] or 0)))
        return {
            "id": "growth_trend",
            "title": f"Growth vs previous {fmt_duration(w)}",
            "summary": None if rows else "No previous window to compare with yet.",
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "cpu_growth_pct", "title": "CPU growth", "unit": "%"},
                {"key": "mem_growth_pct", "title": "Memory growth", "unit": "%"},
            ],
            "rows": rows[:20],
        }

    def check_storage_fill_forecast(self, ctx: _Ctx) -> Section:
        sel, w, now = ctx["sel"], ctx["window_s"], ctx["now"]
        used = {
            (s.labels["namespace"], s.labels["persistentvolumeclaim"]): s.value
            for s in self.m.query(Q.pvc_used(sel), now)
        }
        cap = {
            (s.labels["namespace"], s.labels["persistentvolumeclaim"]): s.value
            for s in self.m.query(Q.pvc_capacity(sel), now)
        }
        slope = {
            (s.labels["namespace"], s.labels["persistentvolumeclaim"]): s.value
            for s in self.m.query(Q.pvc_growth_per_s(sel, w), now)
        }
        rows: list[Row] = []
        for k, u in used.items():
            c = cap.get(k)
            d = slope.get(k)
            days = None
            if c and d and d > 0:
                days = round((c - u) / d / 86400, 1)
            rows.append(
                {
                    "pvc": f"{k[0]}/{k[1]}",
                    "used_pct": round(100 * u / c, 1) if c else None,
                    "growth_mib_per_day": round(d * 86400 / MIB, 1) if d is not None else None,
                    "days_until_full": days,
                }
            )
        rows.sort(key=lambda r: (r["days_until_full"] is None, r["days_until_full"] or 0))
        return {
            "id": "storage_fill_forecast",
            "title": "Storage fill forecast (linear fit over the window)",
            "summary": None if rows else "No PVC volume stats in scope (kubelet_volume_stats_* absent).",
            "columns": [
                {"key": "pvc", "title": "PVC"},
                {"key": "used_pct", "title": "Used", "unit": "%"},
                {"key": "growth_mib_per_day", "title": "Growth", "unit": "MiB/day"},
                {"key": "days_until_full", "title": "Days until full"},
            ],
            "rows": rows,
        }

    def check_restarts_oom(self, ctx: _Ctx) -> Section:
        sel, w, now = ctx["sel"], ctx["window_s"], ctx["now"]
        rst = self._by_dep(Q.dep_restarts(sel, w), now)
        ooms: dict[str, int] = defaultdict(int)
        evictions: dict[str, int] = defaultdict(int)
        if self.events:
            for e in self.events.events(
                self._cluster, ctx["start"], now, ["OOMKilling", "OOMKilled", "Evicted"]
            ):
                key = f"{e.namespace}/{e.deployment or e.pod}"
                if e.reason == "Evicted":
                    evictions[key] += e.count
                else:
                    ooms[key] += e.count
        rows: list[Row] = []
        for k, v in rst.items():
            name = f"{k[0]}/{k[1]}"
            if v >= 0.5 or ooms.get(name) or evictions.get(name):
                rows.append(
                    {
                        "deployment": name,
                        "restarts": round(v),
                        "oom_kills": ooms.get(name, 0),
                        "evictions": evictions.get(name, 0),
                    }
                )
        for name in set(ooms) | set(evictions):
            if not any(r["deployment"] == name for r in rows):
                rows.append(
                    {
                        "deployment": name,
                        "restarts": 0,
                        "oom_kills": ooms.get(name, 0),
                        "evictions": evictions.get(name, 0),
                    }
                )
        rows.sort(key=lambda r: -(r["restarts"] + 10 * r["oom_kills"]))
        return {
            "id": "restarts_oom",
            "title": "Restarts, OOMKills, evictions",
            "summary": None if rows else "No restarts, OOMKills or evictions.",
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "restarts", "title": "Restarts"},
                {"key": "oom_kills", "title": "OOMKills (events)"},
                {"key": "evictions", "title": "Evictions (events)"},
            ],
            "rows": rows,
        }

    def _in_report(self, namespace: str | None, ctx: _Ctx) -> bool:
        """Python twin of the report's namespace selector (patterns, then excludes)."""
        ns = namespace or ""
        if any(fnmatchcase(ns, x) for x in self.cfg.exclude_namespaces):
            return False
        return any(fnmatchcase(ns, x) for x in ctx["namespaces"])

    def check_info_flags_digest(self, ctx: _Ctx) -> Section:
        """Low-severity flags that were collected instead of investigated, grouped per app and problem."""
        groups: dict[tuple[str, str, str], Row] = {}
        day, last = ctx["start"].date(), ctx["now"].date()
        while self.artifacts is not None and day <= last:
            key = digest_key(datetime(day.year, day.month, day.day))
            for ref in sorted(self.artifacts.list(self._cluster, "investigations", key)):
                f = json.loads(self.artifacts.read_bytes(ref))
                seen = datetime.fromisoformat(str(f["observed_at"]))
                sc = f.get("scope") or {}
                if not (ctx["start"] <= seen <= ctx["now"]) or not self._in_report(sc.get("namespace"), ctx):
                    continue
                app = "/".join(p for p in (sc.get("namespace"), sc.get("app")) if p) or "cluster"
                g = groups.setdefault((app, str(f["family"]), str(f["metric"])), {
                    "app": app, "family": f["family"], "signal": f["metric"], "count": 0,
                    "first_seen": seen.isoformat(), "last_seen": seen.isoformat(), "latest": f.get("summary"),
                })  # fmt: skip
                g["count"] += 1
                g["first_seen"] = min(g["first_seen"], seen.isoformat())
                if seen.isoformat() >= g["last_seen"]:
                    g["last_seen"], g["latest"] = seen.isoformat(), f.get("summary")
            day += timedelta(days=1)
        rows = sorted(groups.values(), key=lambda r: (-r["count"], r["app"]))
        return {
            "id": "info_flags_digest",
            "title": "Low-severity signals (collected, not investigated)",
            "summary": None if rows else "No low-severity signals in this window.",
            "columns": [
                {"key": "app", "title": "App"},
                {"key": "family", "title": "Family"},
                {"key": "signal", "title": "Signal"},
                {"key": "count", "title": "Times"},
                {"key": "first_seen", "title": "First"},
                {"key": "last_seen", "title": "Last"},
                {"key": "latest", "title": "Latest"},
            ],
            "rows": rows,
        }

    def check_investigations_summary(self, ctx: _Ctx) -> Section:
        """Investigations started in the window: outcome, runs and agent cost."""
        rows = [
            r
            for r in (
                self.store.investigations_between(self._cluster, ctx["start"], ctx["now"])
                if self.store
                else []
            )
            if self._in_report(r["namespace"], ctx)
        ]
        total = round(sum(r["cost_usd"] for r in rows), 4)
        return {
            "id": "investigations_summary",
            "title": "Investigations",
            "summary": f"{len(rows)} investigations, agent cost {total} USD."
            if rows
            else "No investigations.",
            "total_cost_usd": total,
            "columns": [
                {"key": "app", "title": "App"},
                {"key": "trigger", "title": "Trigger"},
                {"key": "severity", "title": "Severity"},
                {"key": "state", "title": "State"},
                {"key": "runs", "title": "Runs"},
                {"key": "cost_usd", "title": "Cost (USD)"},
                {"key": "follow_up", "title": "Follow-up"},
                {"key": "created_at", "title": "Started"},
            ],
            "rows": rows,
        }

    def check_deploy_verdicts_summary(self, ctx: _Ctx) -> Section:
        rows = (
            self.store.deploy_verdicts_between(self._cluster, ctx["start"], ctx["now"]) if self.store else []
        )
        return {
            "id": "deploy_verdicts_summary",
            "title": "Deploy reviews finished in this window",
            "summary": None if rows else "No deploy reviews finished in this window.",
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "new_image", "title": "Version"},
                {"key": "state", "title": "State"},
                {"key": "verdict", "title": "Verdict"},
                {"key": "finished_at", "title": "Finished"},
            ],
            "rows": rows,
        }

    def _waste_rows(self, ctx: _Ctx) -> list[Row]:
        u = self._usage(ctx)
        cost = self.cfg.cost
        rows: list[Row] = []
        for k in set(u["cpu_req"]) | set(u["mem_req"]):
            cr, mr = u["cpu_req"].get(k) or 0.0, u["mem_req"].get(k) or 0.0
            cp, mp = u["cpu_p95"].get(k) or 0.0, u["mem_p95"].get(k) or 0.0
            idle_cpu = max(cr - cp, 0.0)
            idle_mem_gb = max(mr - mp, 0.0) / 2**30
            usd = (idle_cpu * cost.usd_per_vcpu_hour + idle_mem_gb * cost.usd_per_gb_hour) * HOURS_PER_MONTH
            rows.append(
                {
                    "deployment": f"{k[0]}/{k[1]}",
                    "idle_cpu": round(idle_cpu, 4),
                    "idle_mem_mib": round(idle_mem_gb * 1024, 1),
                    "waste_usd_month": round(usd, 2),
                }
            )
        rows.sort(key=lambda r: -r["waste_usd_month"])
        return rows

    def check_top_waste(self, ctx: _Ctx) -> Section:
        rows = [r for r in self._waste_rows(ctx) if r["waste_usd_month"] > 0][:10]
        return {
            "id": "top_waste",
            "title": "Top 10 waste (requested minus p95 usage)",
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "idle_cpu", "title": "Idle CPU", "unit": "cores"},
                {"key": "idle_mem_mib", "title": "Idle memory", "unit": "MiB"},
                {"key": "waste_usd_month", "title": "Waste", "unit": "USD/month"},
            ],
            "rows": rows,
        }

    def check_cost_waste(self, ctx: _Ctx) -> Section:
        rows = self._waste_rows(ctx)
        total = round(sum(r["waste_usd_month"] for r in rows), 2)
        return {
            "id": "cost_waste",
            "title": "Cost waste",
            "summary": f"Total idle requested capacity ≈ {total} USD/month across {len(rows)} deployments.",
            "columns": [],
            "rows": [],
            "total_usd_month": total,
        }

    def check_right_sizing(self, ctx: _Ctx) -> Section:
        """Rolling right-sizing: per-Deployment window, cut at the newest usage-changing version."""
        rs, cost, now = self.cfg.right_sizing, self.cfg.cost, ctx["now"]
        apps = self._usage(ctx)
        deps = sorted(set(apps["cpu_req"]) | set(apps["mem_req"]))
        windows: dict[DepKey, RollingWindow] = {
            k: rolling_window(
                self.cfg, self.store, Scope(cluster=self.cfg.cluster, namespace=k[0], app=k[1]), now
            )
            for k in deps
        }
        usage_by_window: dict[int, Usage] = {}  # deployments sharing a window length share one set of queries
        for w in {win.window_s for win in windows.values()}:
            usage_by_window[w] = self._usage_for(ctx["sel"], w, now)
        reps = self._by_dep(Q.dep_replicas(ctx["sel"]), now)
        rows: list[Row] = []
        for k in deps:
            win = windows[k]
            u = usage_by_window[win.window_s]
            n = reps.get(k) or 1.0
            cr, mr = (u["cpu_req"].get(k) or 0) / n, (u["mem_req"].get(k) or 0) / n
            cp, mp = (u["cpu_p95"].get(k) or 0) / n, (u["mem_p95"].get(k) or 0) / n
            rec_c, rec_m = cp * rs.request_headroom, mp * rs.request_headroom
            sav = (
                ((cr - rec_c) * cost.usd_per_vcpu_hour + (mr - rec_m) / 2**30 * cost.usd_per_gb_hour)
                * n
                * HOURS_PER_MONTH
            )
            rows.append(
                {
                    "deployment": f"{k[0]}/{k[1]}",
                    "replicas": n,
                    "cpu_request": round(cr, 4),
                    "cpu_p95": round(cp, 4),
                    "cpu_recommended": round(rec_c, 4),
                    "mem_request_mib": round(mr / MIB, 1),
                    "mem_p95_mib": round(mp / MIB, 1),
                    "mem_recommended_mib": round(rec_m / MIB, 1),
                    "savings_usd_month": round(sav, 2),
                    "window": fmt_duration(win.window_s),
                    "confidence": win.confidence,
                    "window_reset_by": win.reset_by,
                }
            )
        rows.sort(key=lambda r: (r["confidence"] == "low", -r["savings_usd_month"]))
        low = [r["deployment"] for r in rows if r["confidence"] == "low"]
        summary = (
            f"request = p{int(rs.request_quantile * 100)} × {rs.request_headroom} per pod over a rolling "
            f"{rs.window} window, shortened when a deploy review found a CPU/memory change."
        )
        if low:
            summary += (
                f" Low confidence (under {rs.low_confidence_below} of comparable data): "
                + ", ".join(low)
                + "."
            )
        return {
            "id": "right_sizing",
            "title": "Right-sizing (rolling)",
            "summary": summary,
            "low_confidence": low,
            "columns": [
                {"key": "deployment", "title": "Deployment"},
                {"key": "replicas", "title": "Replicas"},
                {"key": "cpu_request", "title": "CPU req", "unit": "cores"},
                {"key": "cpu_p95", "title": "CPU p95", "unit": "cores"},
                {"key": "cpu_recommended", "title": "CPU rec", "unit": "cores"},
                {"key": "mem_request_mib", "title": "Mem req", "unit": "MiB"},
                {"key": "mem_p95_mib", "title": "Mem p95", "unit": "MiB"},
                {"key": "mem_recommended_mib", "title": "Mem rec", "unit": "MiB"},
                {"key": "savings_usd_month", "title": "Savings", "unit": "USD/month"},
                {"key": "window", "title": "Window"},
                {"key": "confidence", "title": "Confidence"},
            ],
            "rows": rows[:10],
        }


def window_seconds(window: str) -> int:
    return parse_duration(window)
