"""Deploy comparison: old image vs new image (traffic-normalized), plus same window last week.

All numbers come from here. Narrators only phrase this output (CLAUDE.md: the LLM never computes numbers).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from deploy_impact.config import Config, parse_duration
from deploy_impact.metrics import queries as Q
from deploy_impact.metrics.source import MetricsSource, scalar

LAST_WEEK = timedelta(days=7)
MIN_WINDOW_S = 120  # below 4 scrapes at 30s nothing is trustworthy
MEMORY_IMPROVEMENT_MIN_WINDOW_S = 6 * 3600


@dataclass
class DeployTarget:
    namespace: str
    deployment: str
    old_image: str | None
    new_image: str
    rollout_started_at: datetime
    rollout_completed_at: datetime
    service: str | None = None
    min_requests: int | None = None  # job spec snapshot (config + annotations); None → config

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.deployment}"


@dataclass
class WindowStats:
    label: str
    start: str
    end: str
    image: str | None
    pods: list[str]
    covered_s: float = 0.0
    requests_total: float | None = None
    rps: float | None = None
    cpu_cores: float | None = None
    cpu_ms_per_request: float | None = None
    memory_per_pod_mib: float | None = None
    memory_mib_per_rps: float | None = None
    latency_p95_ms: float | None = None
    error_rate_pct: float | None = None
    throttling_pct: float | None = None
    restarts: float | None = None
    oom_kills: int | None = None


@dataclass
class CheckResult:
    name: str
    metric: str
    unit: str
    baseline: float | None
    candidate: float | None
    last_week: float | None
    change: float | None  # % for relative metrics, percentage points for rates
    change_kind: str  # "pct" | "pp" | "abs"
    threshold: float
    status: str  # regression | improvement | ok | no_data | not_attributed
    note: str = ""


@dataclass
class RightSizing:
    resource: str
    unit: str
    current_request: float | None
    current_limit: float | None
    p95: float | None
    peak: float | None
    recommended_request: float | None
    recommended_limit: float | None
    replicas: float | None
    monthly_savings_usd: float | None
    basis: str


@dataclass
class DeployAnalysis:
    target: dict[str, str | None]
    checkpoint: str
    evaluated_at: str
    window_s: int
    min_requests: int
    verdict: str  # regression | improvement | no_significant_change | insufficient_data
    publish: bool
    windows: dict[str, WindowStats]
    checks: list[CheckResult]
    right_sizing: list[RightSizing] = field(default_factory=list)
    oom_events: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    code_changes: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _r(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


class Analyzer:
    def __init__(self, cfg: Config, metrics: MetricsSource):
        self.cfg, self.m = cfg, metrics
        self.step = cfg.metrics.step
        self.step_s = parse_duration(cfg.metrics.step)
        self.rate_w = cfg.metrics.rate_window
        self.series = Q.series_for(cfg.metrics.series == "recorded", self.rate_w)

    # ---------- primitives ----------

    def _val(self, promql: str, at: datetime) -> float | None:
        return scalar(self.m.query(promql, at))

    def pods_of(self, ns: str, dep: str, image: str | None, start: datetime, end: datetime) -> list[str]:
        window_s = int((end - start).total_seconds())
        res = self.m.query(Q.version_pods(ns, dep, image, window_s, self.step), end)
        return sorted(s.labels["pod"] for s in res if "pod" in s.labels)

    def window_stats(
        self,
        label: str,
        t: DeployTarget,
        image: str | None,
        start: datetime,
        end: datetime,
    ) -> WindowStats:
        ns, dep = t.namespace, t.deployment
        w = WindowStats(label, start.isoformat(), end.isoformat(), image, [])
        window_s = int((end - start).total_seconds())
        if window_s < MIN_WINDOW_S:
            return w
        w.pods = self.pods_of(ns, dep, image, start, end)
        if not w.pods:
            return w
        pr = Q.pods_regex(w.pods)
        prof = self.cfg.traffic.profile_for(ns, dep)
        svc = t.service or dep
        tpl_pods = pr if prof.per_pod else ".*"

        def traffic(tpl: str) -> str:
            return Q.traffic(tpl, ns, dep, svc, tpl_pods, self.rate_w)

        rps_expr = traffic(prof.requests)
        w.rps = self._val(Q.window_avg(rps_expr, window_s, self.step), end)
        steps = self._val(Q.window_count(rps_expr, window_s, self.step), end)
        w.covered_s = (steps or 0) * self.step_s
        w.requests_total = None if w.rps is None else w.rps * w.covered_s
        err = self._val(Q.window_avg(traffic(prof.errors), window_s, self.step), end)
        if w.rps:
            w.error_rate_pct = 100.0 * (err or 0.0) / w.rps
        lat = self._val(Q.window_avg(traffic(prof.latency_p95), window_s, self.step), end)
        w.latency_p95_ms = None if lat is None else lat * 1000
        w.cpu_cores = self._val(Q.cpu_cores(ns, pr, window_s, self.step, self.series), end)
        if w.cpu_cores is not None and w.rps:
            w.cpu_ms_per_request = 1000.0 * w.cpu_cores / w.rps
        mem = self._val(Q.memory_per_pod_avg(ns, pr, window_s, self.series), end)
        w.memory_per_pod_mib = None if mem is None else mem / 2**20
        if w.memory_per_pod_mib is not None and w.rps:
            w.memory_mib_per_rps = w.memory_per_pod_mib * len(w.pods) / w.rps
        thr = self._val(Q.throttling_ratio(ns, pr, window_s, self.step, self.series), end)
        w.throttling_pct = None if thr is None else 100.0 * thr
        w.restarts = self._val(Q.restarts(ns, pr, window_s), end)
        w.oom_kills = int(self._val(Q.oom_terminations(ns, pr, window_s, self.step), end) or 0)
        return w

    # ---------- comparison ----------

    def _compare(
        self,
        name: str,
        metric: str,
        unit: str,
        base: float | None,
        cand: float | None,
        lw: float | None,
        threshold: float,
        kind: str,
    ) -> CheckResult:
        res = CheckResult(name, metric, unit, _r(base), _r(cand), _r(lw), None, kind, threshold, "no_data")
        if base is None or cand is None:
            return res

        def delta(a: float, b: float) -> float | None:
            if kind == "pp":
                return b - a
            if a == 0:
                return None if b == 0 else float("inf")
            return 100.0 * (b - a) / a

        d = delta(base, cand)
        res.change = None if d is None or d == float("inf") else _r(d, 1)
        if d is None:
            res.status = "ok"
            return res
        if d > threshold:
            res.status = "regression"
            if lw is not None:
                d_lw = delta(lw, cand)
                if d_lw is not None and d_lw <= threshold:
                    res.status = "ok"
                    res.note = "worse than before the rollout but in line with the same window last week"
        elif d < -threshold:
            res.status = "improvement"
        else:
            res.status = "ok"
        return res

    def checks(
        self, b: WindowStats, c: WindowStats, lw: WindowStats | None, window_s: int = 0
    ) -> list[CheckResult]:
        th = self.cfg.thresholds
        want = set(self.cfg.deploy_review.checks)
        L = lw or WindowStats("none", "", "", None, [])
        out: list[CheckResult] = []
        if "cpu_per_request" in want:
            out.append(
                self._compare(
                    "cpu_per_request",
                    "CPU per request",
                    "ms",
                    b.cpu_ms_per_request,
                    c.cpu_ms_per_request,
                    L.cpu_ms_per_request,
                    th.cpu_per_request_pct,
                    "pct",
                )
            )
        if "memory_per_request" in want:
            # Memory does not scale with traffic: the verdict uses working set per pod; MiB/rps is informative.
            out.append(
                self._compare(
                    "memory_per_request",
                    "Memory per pod (working set)",
                    "MiB",
                    b.memory_per_pod_mib,
                    c.memory_per_pod_mib,
                    L.memory_per_pod_mib,
                    th.memory_per_pod_pct,
                    "pct",
                )
            )
            m = out[-1]
            if m.status == "improvement" and window_s < MEMORY_IMPROVEMENT_MIN_WINDOW_S:
                # Measured on kind: young pods hold less memory (cold caches, small heaps). A drop right after a
                # rollout is pod age, not the code; only longer windows can show a real improvement.
                m.status = "ok"
                m.note = (
                    "lower, but new pods are young; memory improvements are judged from the 6h checkpoint on"
                )
        if "latency_p95" in want:
            out.append(
                self._compare(
                    "latency_p95",
                    "Latency p95",
                    "ms",
                    b.latency_p95_ms,
                    c.latency_p95_ms,
                    L.latency_p95_ms,
                    th.latency_p95_pct,
                    "pct",
                )
            )
        if "error_rate" in want:
            out.append(
                self._compare(
                    "error_rate",
                    "Error rate (5xx)",
                    "%",
                    b.error_rate_pct,
                    c.error_rate_pct,
                    L.error_rate_pct,
                    th.error_rate_pp,
                    "pp",
                )
            )
        if "throttling" in want:
            out.append(
                self._compare(
                    "throttling",
                    "CPU throttling",
                    "%",
                    b.throttling_pct,
                    c.throttling_pct,
                    L.throttling_pct,
                    th.throttling_pp,
                    "pp",
                )
            )
        if "restarts_oom" in want:
            r = CheckResult(
                "restarts_oom",
                "Restarts / OOMKills",
                "count",
                _r(b.restarts, 0),
                _r(c.restarts, 0),
                _r(L.restarts, 0) if lw else None,
                None,
                "abs",
                1,
                "no_data",
            )
            if c.restarts is not None:
                base = b.restarts or 0.0
                r.change = _r(c.restarts - base, 0)
                if (c.oom_kills or 0) > (b.oom_kills or 0) or (c.restarts - base) > 1:
                    r.status = "regression"
                    r.note = f"{c.oom_kills or 0} container(s) last terminated by OOMKill"
                else:
                    r.status = "ok"
            out.append(r)
        return out

    # ---------- right-sizing ----------

    def right_sizing(
        self, ns: str, dep: str, pods: list[str], start: datetime, end: datetime
    ) -> list[RightSizing]:
        rs, cost = self.cfg.right_sizing, self.cfg.cost
        if not pods:
            return []
        pr = Q.pods_regex(pods)
        window_s = int((end - start).total_seconds())
        reps = self._val(Q.replicas(ns, dep), end)
        out = []
        for resource, unit, p95_q, peak_q, div, rate in (
            (
                "cpu",
                "cores",
                Q.cpu_per_pod_quantile(ns, pr, window_s, self.step, self.series, rs.request_quantile),
                Q.cpu_per_pod_peak(ns, pr, window_s, self.step, self.series),
                1.0,
                cost.usd_per_vcpu_hour,
            ),
            (
                "memory",
                "MiB",
                Q.memory_per_pod_quantile(ns, pr, window_s, self.step, rs.request_quantile, self.series),
                Q.memory_per_pod_peak(ns, pr, window_s, self.step, self.series),
                2**20,
                cost.usd_per_gb_hour,
            ),
        ):
            p95 = self._val(p95_q, end)
            peak = self._val(peak_q, end)
            req = self._val(Q.resource_per_pod("requests", ns, pr, resource), end)
            lim = self._val(Q.resource_per_pod("limits", ns, pr, resource), end)
            p95u = None if p95 is None else p95 / div
            peaku = None if peak is None else peak / div
            requ = None if req is None else req / div
            limu = None if lim is None else lim / div
            rec_req = None if p95u is None else p95u * rs.request_headroom
            rec_lim = None if peaku is None else peaku * rs.limit_headroom
            savings = None
            if requ is not None and rec_req is not None and reps:
                per_unit_month = rate * 730 * (1 / 1024 if resource == "memory" else 1)  # MiB → GB
                savings = (requ - rec_req) * reps * per_unit_month
            nd = 4 if resource == "cpu" else 1
            out.append(
                RightSizing(
                    resource,
                    unit,
                    _r(requ, nd),
                    _r(limu, nd),
                    _r(p95u, nd),
                    _r(peaku, nd),
                    _r(rec_req, nd),
                    _r(rec_lim, nd),
                    reps,
                    _r(savings, 2),
                    f"request = p{int(rs.request_quantile * 100)} × {rs.request_headroom}, "
                    f"limit = peak × {rs.limit_headroom}, window {start.isoformat()} → {end.isoformat()}"
                    + (" (placeholder cost rates)" if cost.placeholder else ""),
                )
            )
        return out

    # ---------- entry point ----------

    def analyze_deploy(
        self,
        t: DeployTarget,
        checkpoint_s: int,
        now: datetime,
        *,
        final: bool = False,
        early: bool = False,
    ) -> DeployAnalysis:
        _, min_requests = self.cfg.deploy_review.for_target(t.namespace, t.deployment)
        if t.min_requests is not None:
            min_requests = t.min_requests
        cand_end = min(t.rollout_completed_at + timedelta(seconds=checkpoint_s), now)
        warmup = timedelta(seconds=parse_duration(self.cfg.deploy_review.warmup))
        cand_start = t.rollout_completed_at + warmup
        if (cand_end - cand_start).total_seconds() < MIN_WINDOW_S:
            cand_start = t.rollout_completed_at  # too short to drop the warm-up; flagged below
        length = cand_end - cand_start
        base_end = t.rollout_started_at
        base_start = base_end - length
        notes: list[str] = []
        if cand_start == t.rollout_completed_at and warmup.total_seconds() > 0:
            notes.append("window too short to exclude the warm-up period; young pods may skew memory/CPU")

        cand = self.window_stats("candidate", t, t.new_image, cand_start, cand_end)
        base = self.window_stats("baseline", t, t.old_image, base_start, base_end)
        lw = None
        if "same_window_last_week" in self.cfg.deploy_review.compare:
            lw = self.window_stats("last_week", t, None, cand_start - LAST_WEEK, cand_end - LAST_WEEK)
            if not lw.pods:
                notes.append("no data for the same window last week; compared with pre-rollout baseline only")
                lw = None
        windows = {"baseline": base, "candidate": cand}
        if lw:
            windows["last_week"] = lw

        checks = self.checks(base, cand, lw, int(length.total_seconds()))
        traffic_ok = all(
            (w.requests_total or 0) >= min_requests
            for w in (base, cand)
            if w.label in ("baseline", "candidate")
        )
        if not cand.pods:
            verdict = "insufficient_data"
            notes.append("no pods of the new image found in the candidate window")
        elif not traffic_ok:
            verdict = "insufficient_data"
            notes.append(
                f"traffic below min_requests={min_requests} "
                f"(baseline {_r(base.requests_total, 0)}, candidate {_r(cand.requests_total, 0)})"
            )
        elif any(c.status == "regression" for c in checks):
            verdict = "regression"
        elif any(c.status == "improvement" for c in checks):
            verdict = "improvement"
        else:
            verdict = "no_significant_change"

        publish = True
        if early:
            mult = self.cfg.thresholds.early_warning_multiplier
            clearly_bad = any(
                c.status == "regression" and (c.change_kind == "abs" or (c.change or 0) > mult * c.threshold)
                for c in checks
            )
            publish = verdict == "regression" and clearly_bad
            if not publish:
                notes.append(
                    "early checkpoint: stored, not published (only clearly bad results are published)"
                )

        rsz = self.right_sizing(t.namespace, t.deployment, cand.pods, cand_start, cand_end) if final else []
        return DeployAnalysis(
            target={
                "namespace": t.namespace,
                "deployment": t.deployment,
                "old_image": t.old_image,
                "new_image": t.new_image,
                "rollout_started_at": t.rollout_started_at.isoformat(),
                "rollout_completed_at": t.rollout_completed_at.isoformat(),
            },
            checkpoint=f"{checkpoint_s}s",
            evaluated_at=now.isoformat(),
            window_s=int(length.total_seconds()),
            min_requests=min_requests,
            verdict=verdict,
            publish=publish,
            windows={k: _round_window(v) for k, v in windows.items()},
            checks=checks,
            right_sizing=rsz,
            notes=notes,
        )


def _round_window(w: WindowStats) -> WindowStats:
    for f in (
        "covered_s",
        "requests_total",
        "rps",
        "cpu_cores",
        "cpu_ms_per_request",
        "memory_per_pod_mib",
        "memory_mib_per_rps",
        "latency_p95_ms",
        "error_rate_pct",
        "throttling_pct",
        "restarts",
    ):
        v = getattr(w, f)
        if v is not None:
            setattr(w, f, round(v, 4 if f == "cpu_cores" else 3))
    return w
