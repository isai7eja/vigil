"""Rolling right-sizing window (plan 2.4).

Right-sizing uses rolling per-Deployment data (default 7d). If a deploy review in that window found a
significant CPU or memory change, the window starts when that version finished rolling out: older data
describes different code. Less data → lower confidence:
- low: under `low_confidence_below` (default 24h) of data,
- medium: under `high_confidence_from` (default 3d),
- high: otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from deploy_impact.config import Config, parse_duration
from deploy_impact.scope import Scope

Confidence = Literal["low", "medium", "high"]
USAGE_CHECKS = ("cpu_per_request", "memory_per_request")
SIGNIFICANT = ("regression", "improvement")


class DeployJobs(Protocol):
    def deploy_jobs(self, scope: Scope, limit: int = 50) -> list[Any]: ...


@dataclass(frozen=True)
class RollingWindow:
    start: datetime
    window_s: int
    confidence: Confidence
    reset_by: str | None  # image whose deploy review changed usage, if it shortened the window

    @property
    def basis(self) -> str:
        why = (
            f" (starts at {self.reset_by}: its deploy review found a CPU/memory change)"
            if self.reset_by
            else ""
        )
        return f"rolling window since {self.start.isoformat()}{why}; {self.confidence} confidence"


def _usage_changed(job: Any) -> bool:
    """True if any checkpoint of the job's deploy review saw a significant CPU or memory change."""
    for r in job.results or []:
        for c in (r.get("analysis") or {}).get("checks", []):
            if c.get("name") in USAGE_CHECKS and c.get("status") in SIGNIFICANT:
                return True
    return False


def confidence_for(span: timedelta, cfg: Config) -> Confidence:
    rs = cfg.right_sizing
    if span < timedelta(seconds=parse_duration(rs.low_confidence_below)):
        return "low"
    if span < timedelta(seconds=parse_duration(rs.high_confidence_from)):
        return "medium"
    return "high"


def rolling_window(cfg: Config, store: DeployJobs | None, scope: Scope, now: datetime) -> RollingWindow:
    """Window for one app: default length, cut at the newest usage-changing version."""
    start = now - timedelta(seconds=parse_duration(cfg.right_sizing.window))
    reset_by = None
    if store is not None and scope.app:
        for j in reversed(store.deploy_jobs(scope)):
            done = j.rollout_completed_at
            if done is None:  # never finished rolling out: no data of its own; look at older versions
                continue
            if done <= start:
                break
            if j.state != "rolled_back" and _usage_changed(j):
                start, reset_by = (
                    done + timedelta(seconds=parse_duration(cfg.deploy_review.warmup)),
                    j.new_image,
                )
                break
    start = min(start, now)
    span = now - start
    return RollingWindow(start, int(span.total_seconds()), confidence_for(span, cfg), reset_by)
