"""Flags: the detector's (or Alertmanager's) statement that something is worth investigating.

A flag's fingerprint is (cluster, namespace, app, problem family). Families group metrics that describe the
same underlying problem, so an Alertmanager `DeployImpactOOMBurst` and a detector memory regression on the
same app dedupe into one investigation (plan Phase 7.8 acceptance).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from deploy_impact.scope import Scope

Trigger = Literal[
    "deploy_regression", "batch_regression", "scan_anomaly", "oom_burst", "storage_forecast_lt_7d", "alert"
]
Family = Literal["memory", "cpu", "errors", "latency", "storage", "availability"]

METRIC_FAMILY: dict[str, Family] = {
    "memory_per_request": "memory",
    "memory_per_pod": "memory",
    "restarts_oom": "memory",
    "cpu_per_request": "cpu",
    "throttling": "cpu",
    "error_rate": "errors",
    "latency_p95": "latency",
    "storage_fill_forecast": "storage",
}

ALERT_MAP: dict[str, tuple[Trigger, Family]] = {
    "DeployImpactOOMBurst": ("oom_burst", "memory"),
    "DeployImpactErrorSpike": ("alert", "errors"),
    "DeployImpactThrottling": ("alert", "cpu"),
    "DeployImpactPVCFull": ("storage_forecast_lt_7d", "storage"),
    "DeployImpactCrashLoop": ("alert", "availability"),
}


class Flag(BaseModel):
    """One reason to investigate. `facts` holds the detector's numbers; the agent never recomputes them."""

    trigger: Trigger
    family: Family
    scope: Scope
    metric: str
    source: Literal["detector", "alertmanager"] = "detector"
    observed_at: datetime
    summary: str
    facts: dict[str, Any] = Field(default_factory=dict)
    parent_job_id: str | None = None

    @property
    def fingerprint(self) -> str:
        """Stable id for dedupe and cooldown: same app + same problem family → same fingerprint."""
        raw = f"{self.scope.cluster}/{self.scope.namespace or ''}/{self.scope.app or ''}/{self.family}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def family_of(metric: str) -> Family:
    """Problem family of a check/metric name.

    Raises:
        KeyError: for metric names the detector does not know.
    """
    return METRIC_FAMILY[metric]


def flag_from_alert(alert: dict[str, Any], cluster: str) -> Flag | None:
    """Turn one Alertmanager (webhook v4) alert into a Flag; None for resolved or unknown alerts.

    The alert's `deployment` label is used as the app (same rule as the scan: app = Deployment name unless an
    Argo Application maps it; decision 0013). PVC alerts are namespace-scoped.
    """
    labels: dict[str, str] = alert.get("labels") or {}
    mapped = ALERT_MAP.get(labels.get("alertname", ""))
    if alert.get("status") != "firing" or mapped is None:
        return None
    trigger, family = mapped
    ns = labels.get("namespace") or None
    app = (labels.get("deployment") or None) if ns else None
    started = alert.get("startsAt")
    return Flag(
        trigger=trigger,
        family=family,
        scope=Scope(cluster=cluster, namespace=ns, app=app),
        metric=labels["alertname"],
        source="alertmanager",
        observed_at=datetime.fromisoformat(started.replace("Z", "+00:00")) if started else datetime.now(UTC),
        # Alertmanager's text may hold numbers Prometheus computed; keep it in facts, not in the summary
        summary=f"{labels['alertname']} firing for {ns or 'cluster'}/{app or '-'}",
        facts={
            "labels": labels,
            "alert_summary": (alert.get("annotations") or {}).get("summary"),
            "alertmanager_fingerprint": alert.get("fingerprint"),
        },
    )
