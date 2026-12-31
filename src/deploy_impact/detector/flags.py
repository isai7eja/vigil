"""Flags: the detector's (or Alertmanager's) statement that something is worth investigating.

A flag's fingerprint is (cluster, namespace, app, problem family). Families group metrics that describe the
same underlying problem, so an Alertmanager `DeployImpactOOMBurst` and a detector memory regression on the
same app dedupe into one investigation (plan Phase 7.8 acceptance).
"""

from __future__ import annotations

import hashlib
from datetime import datetime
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
