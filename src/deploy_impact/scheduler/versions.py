"""Version timeline of one Deployment, derived from its deploy_review jobs (plan 2.4).

Every image change creates exactly one deploy_review job (dedupe key includes the image), so the jobs table
already is the version history; no second copy is kept. The version running before the first job (the
job's `old_image`) has unknown runtime and is treated as stable: it was running when deploy-impact started
watching (decision 0015).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from deploy_impact.store.db import Job


@dataclass(frozen=True)
class Version:
    image: str
    since: datetime | None  # rollout completed (None for the pre-existing version)
    until: datetime | None  # the next version started rolling out (None: still running)
    job_id: str | None
    state: str | None
    verdict: str | None
    early_superseded: bool  # superseded before its first checkpoint result

    def runtime(self, now: datetime) -> timedelta | None:
        if self.since is None:
            return None
        return (self.until or now) - self.since


def _start(j: Job) -> datetime:
    return j.rollout_started_at or j.sync_at or j.created_at


def timeline(jobs: list[Job]) -> list[Version]:
    """Versions in rollout order. `jobs` are one Deployment's deploy_review jobs, oldest first."""
    if not jobs:
        return []
    out: list[Version] = []
    if jobs[0].old_image:
        out.append(Version(jobs[0].old_image, None, _start(jobs[0]), None, None, None, False))
    for i, j in enumerate(jobs):
        if j.new_image is None:
            continue
        nxt = jobs[i + 1] if i + 1 < len(jobs) else None
        out.append(
            Version(
                image=j.new_image,
                since=j.rollout_completed_at or j.sync_at or j.created_at,
                until=_start(nxt) if nxt else None,
                job_id=j.id,
                state=j.state,
                verdict=j.verdict,
                early_superseded=j.state == "superseded" and not j.results,
            )
        )
    return out


def is_stable(v: Version, min_runtime: timedelta, now: datetime) -> bool:
    """Ran at least `min_runtime` without a regression verdict and was not rolled back."""
    if v.state == "rolled_back" or v.verdict == "regression":
        return False
    rt = v.runtime(now)
    return rt is None or rt >= min_runtime


def last_stable(
    versions: list[Version], before: int, min_runtime: timedelta, now: datetime
) -> Version | None:
    """Most recent stable version strictly before index `before` that has an end time (a baseline window)."""
    for v in reversed(versions[:before]):
        if v.until is not None and is_stable(v, min_runtime, now):
            return v
    return None


def trailing_train(versions: list[Version]) -> list[Version]:
    """Consecutive early-superseded versions directly before the newest version (the deploy train)."""
    train: list[Version] = []
    for v in reversed(versions[:-1]):
        if not v.early_superseded:
            break
        train.insert(0, v)
    return train
