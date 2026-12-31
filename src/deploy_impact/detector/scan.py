"""Continuous scan (plan 2.4, D20): is each app healthy and efficient compared with its own seasonal baseline?

Every scan reads the `deploy_impact:*` recording-rule series for all Deployments in scope at once, compares the
current value of each metric with the same time of day on each of the last N days (median + MAD), and keeps a
per-(app, metric) streak. A flag is emitted once, when a streak reaches `consecutive_scans`.
"""

from __future__ import annotations

import json
import logging
import statistics
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from deploy_impact.artifacts.store import ArtifactStore, today_key
from deploy_impact.cluster.annotations import AppOverrides
from deploy_impact.config import Config, parse_duration
from deploy_impact.detector.flags import Flag, family_of
from deploy_impact.metrics import queries as Q
from deploy_impact.metrics.source import MetricsSource
from deploy_impact.scope import Scope

log = logging.getLogger(__name__)
MAD_TO_SIGMA = 1.4826  # MAD × this ≈ standard deviation for normally distributed data
DAY_S = 86400

DepKey = tuple[str, str]  # (namespace, deployment)
Status = Literal["normal", "anomalous", "insufficient_baseline"]


class StreakStore(Protocol):
    def kv_get(self, key: str) -> dict[str, object] | None: ...
    def kv_set(self, key: str, value: dict[str, object]) -> None: ...


class AppResolver(Protocol):
    def app_of(self, namespace: str, deployment: str) -> str: ...
    def overrides_of(self, namespace: str, app: str) -> AppOverrides: ...


@dataclass(frozen=True)
class ScanMetric:
    """How one scan check is read and judged."""

    name: str
    unit: str
    expr: Callable[
        [str, int, Config], str
    ]  # (namespace selector, interval s, config) → PromQL by (ns, deployment)
    scale: float
    floor: Callable[[Config], float]
    floor_kind: Literal["pct", "abs"]


SCAN_METRICS: dict[str, ScanMetric] = {
    "cpu_per_request": ScanMetric(
        "cpu_per_request",
        "ms",
        lambda sel, iv, c: Q.rec_cpu_per_request(sel, iv, c.scan.min_requests),
        1000.0,
        lambda c: c.thresholds.cpu_per_request_pct,
        "pct",
    ),
    "memory_per_request": ScanMetric(
        "memory_per_request",
        "MiB",
        lambda sel, iv, c: Q.rec_memory_per_pod(sel, iv),
        1 / 2**20,
        lambda c: c.thresholds.memory_per_pod_pct,
        "pct",
    ),
    "latency_p95": ScanMetric(
        "latency_p95",
        "ms",
        lambda sel, iv, c: Q.rec_latency_p95(sel, iv),
        1000.0,
        lambda c: c.thresholds.latency_p95_pct,
        "pct",
    ),
    "error_rate": ScanMetric(
        "error_rate",
        "%",
        lambda sel, iv, c: Q.rec_error_ratio(sel, iv),
        100.0,
        lambda c: c.thresholds.error_rate_pp,
        "abs",
    ),
    "throttling": ScanMetric(
        "throttling",
        "%",
        lambda sel, iv, c: Q.rec_throttling(sel, iv),
        100.0,
        lambda c: c.thresholds.throttling_pp,
        "abs",
    ),
    "restarts_oom": ScanMetric(
        "restarts_oom",
        "restarts",
        lambda sel, iv, c: Q.rec_restarts(sel, iv),
        1.0,
        lambda c: c.scan.restarts_floor,
        "abs",
    ),
}


@dataclass
class MetricScan:
    metric: str
    unit: str
    value: float
    baseline_median: float | None
    baseline_mad: float | None
    baseline_samples: int
    robust_z: float | None
    anomalous: bool
    streak: int
    status: Status


@dataclass
class AppScan:
    namespace: str
    deployment: str
    app: str
    metrics: list[MetricScan] = field(default_factory=list)


@dataclass
class ScanResult:
    scanned_at: str
    interval_s: int
    day_s: int
    apps: list[AppScan]
    flags: list[Flag]

    def summary(self) -> dict[str, object]:
        """Compact, JSON-ready summary (no raw series) for the artifact store."""
        return {
            "scanned_at": self.scanned_at,
            "interval_s": self.interval_s,
            "apps": [asdict(a) for a in self.apps],
            "flags": [f.model_dump(mode="json") | {"fingerprint": f.fingerprint} for f in self.flags],
        }


def judge(
    value: float, baseline: list[float], floor: float, floor_kind: str, z_threshold: float, min_samples: int
) -> tuple[Status, float | None, float | None, float | None]:
    """Seasonal anomaly rule. Only increases are anomalous (every scan metric is "higher is worse").

    Returns (status, median, mad, robust_z). An increase is anomalous when it is beyond `z_threshold`
    robust standard deviations AND beyond the noise floor (relative % or absolute), so a perfectly flat
    baseline (MAD = 0) cannot turn a tiny change into a flag.
    """
    if len(baseline) < min_samples:
        return "insufficient_baseline", None, None, None
    med = statistics.median(baseline)
    mad = statistics.median(abs(b - med) for b in baseline)
    sigma = MAD_TO_SIGMA * mad
    z = (value - med) / sigma if sigma > 0 else (float("inf") if value > med else 0.0)
    if floor_kind == "pct":
        # from an exact-zero median any increase is relative-infinite; the z rule still applies
        beyond_floor = value > 0 if med == 0 else 100.0 * (value - med) / med > floor
    else:
        beyond_floor = value - med > floor
    anomalous = value > med and z > z_threshold and beyond_floor
    return ("anomalous" if anomalous else "normal"), med, mad, (None if z == float("inf") else round(z, 2))


class Scanner:
    """Runs one scan over every Deployment in the cluster (minus excluded namespaces).

    Args:
        cfg: validated config (scan, thresholds, dev.time_scale).
        metrics: MetricsSource for the recorded series.
        streaks: key-value store holding per-(app, metric) streak state across scans.
        apps: maps (namespace, deployment) → app name for scopes.
    """

    def __init__(self, cfg: Config, metrics: MetricsSource, streaks: StreakStore, apps: AppResolver):
        self.cfg, self.m, self.streaks, self.apps = cfg, metrics, streaks, apps

    def day_seconds(self) -> int:
        """One "day" of baseline offset; shortened by dev.time_scale so dev clusters get a baseline in hours."""
        return max(int(DAY_S / max(self.cfg.dev.time_scale, 1.0)), parse_duration(self.cfg.scan.interval) * 2)

    def _values(self, metric: ScanMetric, sel: str, interval_s: int, at: datetime) -> dict[DepKey, float]:
        out: dict[DepKey, float] = {}
        for s in self.m.query(metric.expr(sel, interval_s, self.cfg), at):
            ns, dep = s.labels.get("namespace"), s.labels.get("deployment")
            if ns and dep:
                out[(ns, dep)] = s.value * metric.scale
        return out

    def run(self, now: datetime) -> ScanResult:
        sc, an = self.cfg.scan, self.cfg.scan.anomaly
        interval_s = parse_duration(sc.interval)
        day_s = self.day_seconds()
        sel = Q.ns_selector(["*"], self.cfg.exclude_namespaces)
        apps: dict[DepKey, AppScan] = {}
        flags: list[Flag] = []
        for name in sc.checks:
            metric = SCAN_METRICS.get(name)
            if metric is None:  # storage_fill_forecast is namespace-scoped; see scan_storage()
                continue
            current = self._values(metric, sel, interval_s, now)
            history = [
                self._values(metric, sel, interval_s, now - timedelta(seconds=k * day_s))
                for k in range(1, an.baseline_days + 1)
            ]
            for key, value in current.items():
                ns, dep = key
                if self.apps.overrides_of(ns, self.apps.app_of(ns, dep)).exclude:
                    continue
                app = apps.setdefault(key, AppScan(ns, dep, self.apps.app_of(ns, dep)))
                baseline = [h[key] for h in history if key in h]
                status, med, mad, z = judge(
                    value,
                    baseline,
                    metric.floor(self.cfg),
                    metric.floor_kind,
                    an.z_threshold,
                    an.min_baseline_samples,
                )
                streak, emit = self._streak(app, name, status == "anomalous")
                app.metrics.append(
                    MetricScan(
                        name,
                        metric.unit,
                        round(value, 4),
                        _r(med),
                        _r(mad),
                        len(baseline),
                        z,
                        status == "anomalous",
                        streak,
                        status,
                    )
                )
                if emit:
                    flags.append(self._flag(app, name, metric, value, med, mad, z, baseline, now, day_s))
        flags += self.scan_storage(sel, now)
        return ScanResult(
            now.isoformat(),
            interval_s,
            day_s,
            sorted(apps.values(), key=lambda a: (a.namespace, a.deployment)),
            flags,
        )

    def _streak(self, app: AppScan, metric: str, anomalous: bool) -> tuple[int, bool]:
        """Update the streak; emit a flag once when it reaches consecutive_scans. Normal scans reset it."""
        key = f"scan:{self.cfg.cluster}/{app.namespace}/{app.deployment}:{metric}"
        st = self.streaks.kv_get(key) or {}
        streak = int(str(st.get("streak", 0))) + 1 if anomalous else 0
        flagged = bool(st.get("flagged")) and anomalous
        emit = anomalous and not flagged and streak >= self.cfg.scan.anomaly.consecutive_scans
        self.streaks.kv_set(key, {"streak": streak, "flagged": flagged or emit})
        return streak, emit

    def _flag(
        self,
        app: AppScan,
        name: str,
        metric: ScanMetric,
        value: float,
        med: float | None,
        mad: float | None,
        z: float | None,
        baseline: list[float],
        now: datetime,
        day_s: int,
    ) -> Flag:
        return Flag(
            trigger="scan_anomaly",
            family=family_of(name),
            scope=Scope(cluster=self.cfg.cluster, namespace=app.namespace, app=app.app),
            metric=name,
            observed_at=now,
            summary=(
                f"{app.namespace}/{app.deployment}: {name} {round(value, 4)} {metric.unit} vs seasonal median "
                f"{_r(med)} {metric.unit} for {self.cfg.scan.anomaly.consecutive_scans} consecutive scans"
            ),
            facts={
                "deployment": app.deployment,
                "metric": name,
                "unit": metric.unit,
                "value": round(value, 4),
                "baseline_median": _r(med),
                "baseline_mad": _r(mad),
                "baseline_values": [round(b, 4) for b in baseline],
                "robust_z": z,
                "baseline_offset_s": day_s,
                "consecutive_scans": self.cfg.scan.anomaly.consecutive_scans,
            },
        )

    def scan_storage(self, sel: str, now: datetime) -> list[Flag]:
        """PVCs predicted full within `scan.storage_forecast_days` (linear fit over 6h). Namespace-scoped; once per PVC per streak."""
        if "storage_fill_forecast" not in self.cfg.scan.checks:
            return []
        flags = []
        for s in self.m.query(Q.rec_pvc_days_until_full(sel), now):
            ns, pvc = s.labels.get("namespace"), s.labels.get("persistentvolumeclaim")
            if not ns or not pvc:
                continue
            key = f"scan:{self.cfg.cluster}/{ns}/pvc/{pvc}:storage"
            st = self.streaks.kv_get(key) or {}
            due = 0 <= s.value < self.cfg.scan.storage_forecast_days
            if due and not st.get("flagged"):
                flags.append(
                    Flag(
                        trigger="storage_forecast_lt_7d",
                        family="storage",
                        scope=Scope(cluster=self.cfg.cluster, namespace=ns),
                        metric="storage_fill_forecast",
                        observed_at=now,
                        summary=f"{ns}/{pvc} predicted full in {round(s.value, 1)} days",
                        facts={"pvc": pvc, "days_until_full": round(s.value, 2)},
                    )
                )
            self.streaks.kv_set(key, {"flagged": due})
        return flags


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 4)


def write_scan_summaries(
    artifacts: ArtifactStore, result: ScanResult, cluster: str, now: datetime
) -> list[str]:
    """Append each app's compact scan entry to `{ns}/{app}/scans/{date}/{HH}.json` (plan 2.8).

    Only the replica that claimed the scan slot writes, so read-modify-write per hour file is race-free.
    """
    refs = []
    flagged = {(f.scope.namespace, f.facts.get("deployment")): f.fingerprint for f in result.flags}
    for app in result.apps:
        scope = Scope(cluster=cluster, namespace=app.namespace, app=app.app)
        key, name = today_key(now), f"{now:%H}.json"
        existing = [r for r in artifacts.list(scope, "scans", key) if r.endswith("/" + name)]
        entries: list[object] = json.loads(artifacts.read_bytes(existing[0])) if existing else []
        entries.append(
            {
                "scanned_at": result.scanned_at,
                "deployment": app.deployment,
                "metrics": [asdict(m) for m in app.metrics],
                "flag": flagged.get((app.namespace, app.deployment)),
            }
        )
        refs.append(artifacts.write_json(scope, "scans", key, name, entries))
    return refs
