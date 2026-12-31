"""Flags: the detector's (or Alertmanager's) statement that something is worth investigating.

A flag's fingerprint is (cluster, namespace, app, problem family). Families group metrics that describe the
same underlying problem, so an Alertmanager `DeployImpactOOMBurst` and a detector memory regression on the
same app dedupe into one investigation.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from deploy_impact.scope import Scope

Trigger = Literal[
    "deploy_regression", "batch_regression", "scan_anomaly", "oom_burst", "storage_forecast_lt_7d",
    "memory_forecast", "alert",
]  # fmt: skip
Family = Literal["memory", "cpu", "errors", "latency", "storage", "availability"]
FAMILIES: tuple[Family, ...] = ("memory", "cpu", "errors", "latency", "storage", "availability")
Severity = Literal["critical", "warning", "info"]
# Team alerts opt in with this label; routed by a second Alertmanager route.
OPT_IN_LABEL, OPT_IN_VALUE = "agent", "investigate"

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
    "DeployImpactMemoryForecast": ("memory_forecast", "memory"),
}


class Flag(BaseModel):
    """One reason to investigate. `facts` holds the detector's numbers; the agent never recomputes them."""

    trigger: Trigger
    family: Family
    scope: Scope
    metric: str
    source: Literal["detector", "alertmanager"] = "detector"
    severity: Severity = "warning"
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


def _mapping(labels: dict[str, str]) -> tuple[Trigger, Family] | None:
    """Our own DeployImpact* alerts by name; any other alert only with `agent=investigate` and a namespace."""
    mapped = ALERT_MAP.get(labels.get("alertname", ""))
    if mapped is not None:
        return mapped
    if labels.get(OPT_IN_LABEL) == OPT_IN_VALUE and labels.get("namespace"):
        fam = labels.get("family", "")
        return "alert", next((f for f in FAMILIES if f == fam), "availability")
    return None


def severity_of(labels: dict[str, str]) -> Severity:
    """Alert `severity` label → flag severity; unknown values count as warning."""
    sev = labels.get("severity", "warning")
    return "critical" if sev == "critical" else "info" if sev in ("info", "none") else "warning"


def flag_from_alert(alert: dict[str, Any], cluster: str) -> Flag | None:
    """Turn one firing Alertmanager (webhook v4) alert into a Flag; None for resolved or unknown alerts.

    The alert's `deployment` label is used as the app (same rule as the scan: app = Deployment name unless an
    Argo Application maps it). PVC alerts are namespace-scoped.
    """
    labels: dict[str, str] = alert.get("labels") or {}
    mapped = _mapping(labels)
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
        severity=severity_of(labels),
        observed_at=datetime.fromisoformat(started.replace("Z", "+00:00")) if started else datetime.now(UTC),
        # Alertmanager's text may hold numbers Prometheus computed; keep it in facts, not in the summary
        summary=f"{labels['alertname']} firing for {ns or 'cluster'}/{app or '-'}",
        facts={
            "labels": labels,
            "alert_summary": (alert.get("annotations") or {}).get("summary"),
            "alertmanager_fingerprint": alert.get("fingerprint"),
        },
    )


def resolution_from_alert(alert: dict[str, Any], cluster: str) -> tuple[Scope, str, dict[str, Any]] | None:
    """A resolved alert we would have investigated → (scope, fingerprint, timeline entry); else None."""
    labels: dict[str, str] = alert.get("labels") or {}
    if alert.get("status") != "resolved" or _mapping(labels) is None:
        return None
    firing = flag_from_alert(alert | {"status": "firing"}, cluster)
    assert firing is not None  # same labels, so it maps
    entry = {"event": "resolved", "alert": labels.get("alertname"), "started_at": alert.get("startsAt"),
             "ended_at": alert.get("endsAt"), "alertmanager_fingerprint": alert.get("fingerprint")}  # fmt: skip
    return firing.scope, firing.fingerprint, entry
