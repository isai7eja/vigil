"""Job store (Postgres 16; SQLite only for unit tests). Jobs are rows: restarts lose nothing.

Claiming: `SELECT ... FOR UPDATE SKIP LOCKED` + a lease, so two workers never run the same job and a job whose
worker died is picked up again after the lease expires.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import (
    JSON,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import CursorResult, Dialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.sql import Select
from sqlalchemy.types import TypeDecorator

from deploy_impact.scope import Scope

JSONType = JSON().with_variant(JSONB(), "postgresql")

DEPLOY_ACTIVE = ("waiting_for_rollout", "observing")
CLAIM_CANDIDATES = 20  # due investigations considered per claim when picking by severity
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
DEPLOY_FINAL = ("completed", "superseded", "rolled_back", "insufficient_data")
REPORT_ACTIVE = ("scheduled", "running")
ACTIVE_STATES = DEPLOY_ACTIVE + REPORT_ACTIVE
# Investigations have their own queue (claim_investigation): only a worker with an agent runner takes them.
INVESTIGATION_ACTIVE = ("queued", "running")
INVESTIGATION_FINAL = ("published", "no_findings", "rejected", "failed", "budget_exceeded")
KV_INSERT_RETRIES = 1  # a lost first-insert race is retried once against the winner's row
LEASE = timedelta(minutes=5)


class UTCDateTime(TypeDecorator[datetime]):
    """Always timezone-aware UTC in Python, whatever the backend stores."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def process_result_value(self, value: Any | None, dialect: Dialect) -> datetime | None:
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    type: Mapped[str] = mapped_column(String(32))  # deploy_review | periodic_report
    dedupe_key: Mapped[str] = mapped_column(String(512))
    spec: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    state: Mapped[str] = mapped_column(String(32))
    next_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )  # argo_webhook | ci | poller | scheduler
    # deploy_review
    cluster: Mapped[str | None] = mapped_column(String(128), nullable=True)
    namespace: Mapped[str | None] = mapped_column(String(253), nullable=True)
    deployment: Mapped[str | None] = mapped_column(String(253), nullable=True)
    app: Mapped[str | None] = mapped_column(String(253), nullable=True)  # scope app
    argo_app: Mapped[str | None] = mapped_column(String(253), nullable=True)
    old_image: Mapped[str | None] = mapped_column(String(512), nullable=True)
    new_image: Mapped[str | None] = mapped_column(String(512), nullable=True)
    gitops_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    old_source_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_source_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rollout_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rollout_completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    checkpoint_index: Mapped[int] = mapped_column(Integer, default=0)
    batch_versions: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)  # batch_review only
    # periodic_report
    report_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        Index("ix_jobs_due", "next_run_at"),
        Index("ix_jobs_target", "namespace", "deployment"),
        Index("ix_jobs_scope", "cluster", "namespace", "app"),
        # One active job per dedupe key (deploy: cluster/ns/deployment/new_image; report: name/fire time).
        Index(
            "ux_jobs_active_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text("state IN ('waiting_for_rollout','observing','scheduled','running')"),
            sqlite_where=text("state IN ('waiting_for_rollout','observing','scheduled','running')"),
        ),
    )

    def as_dict(self) -> dict[str, Any]:
        d = {c.name: getattr(self, c.name) for c in self.__table__.columns}
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in d.items()}


class Event(Base):
    __tablename__ = "events"
    uid: Mapped[str] = mapped_column(String(200), primary_key=True)
    cluster: Mapped[str | None] = mapped_column(String(128), nullable=True)
    namespace: Mapped[str] = mapped_column(String(253))
    kind: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(253))
    deployment: Mapped[str | None] = mapped_column(String(253), nullable=True)
    reason: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(32), default="Normal")
    message: Mapped[str] = mapped_column(Text, default="")
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime())
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime())
    __table_args__ = (
        Index("ix_events_time", "last_seen"),
        Index("ix_events_target", "namespace", "deployment"),
        Index("ix_events_scope", "cluster", "namespace", "deployment"),
    )


class KV(Base):
    __tablename__ = "kv_state"
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


def _claim_order(j: Job) -> tuple[int, datetime]:
    sev = ((j.spec or {}).get("flag") or {}).get("severity", "warning")
    return SEVERITY_ORDER.get(sev, SEVERITY_ORDER["warning"]), j.created_at


def _job_scope(q: Select[Job], scope: Scope) -> Select[Job]:
    """Every domain query on jobs is scoped: cluster always, namespace/app when the scope has them."""
    q = q.where(Job.cluster == scope.cluster)
    if scope.namespace:
        q = q.where(Job.namespace == scope.namespace)
    if scope.app:
        q = q.where(Job.app == scope.app)
    return q


def _event_scope(q: Select[Event], scope: Scope) -> Select[Event]:
    """Events are per pod; their app is the owning Deployment."""
    q = q.where(Event.cluster == scope.cluster)
    if scope.namespace:
        q = q.where(Event.namespace == scope.namespace)
    if scope.app:
        q = q.where(Event.deployment == scope.app)
    return q


def _require_app(scope: Scope) -> None:
    if not scope.app:
        raise ValueError(f"scope {scope} must name an app for this query")


class Store:
    """Persistence. Domain methods take a `Scope`; `get`/`claim_due`/`save`/`list_jobs`/`count_jobs` and
    pruning are operational (by id, or the worker queue) and deliberately cluster-wide."""

    def __init__(self, url: str, create: bool = False):
        self.engine = create_engine(url, pool_pre_ping=True, future=True)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        self.is_pg = self.engine.dialect.name == "postgresql"
        if create:
            Base.metadata.create_all(self.engine)

    # ---------- generic ----------

    def get(self, job_id: str) -> Job | None:
        with self.Session() as s:
            return s.get(Job, job_id)

    def insert_job(self, **fields: Any) -> Job | None:
        """Insert; returns None if an active job with the same dedupe_key exists (race-safe via unique index)."""
        with self.Session() as s:
            j = Job(**fields)
            s.add(j)
            try:
                s.commit()
            except IntegrityError:
                s.rollback()
                return None
            return j

    def active_jobs_for(self, scope: Scope) -> list[Job]:
        """Active deploy reviews of one app."""
        _require_app(scope)
        with self.Session() as s:
            q = select(Job).where(Job.type == "deploy_review", Job.state.in_(DEPLOY_ACTIVE))
            return list(s.scalars(_job_scope(q, scope).order_by(Job.created_at)))

    def deploy_jobs(self, scope: Scope, limit: int = 50) -> list[Job]:
        """One app's most recent deploy_review jobs, oldest first (its version timeline)."""
        _require_app(scope)
        with self.Session() as s:
            q = select(Job).where(Job.type == "deploy_review")
            rows = list(s.scalars(_job_scope(q, scope).order_by(Job.created_at.desc()).limit(limit)))
        return rows[::-1]

    def active_batches_for(self, scope: Scope) -> list[Job]:
        _require_app(scope)
        with self.Session() as s:
            q = select(Job).where(Job.type == "batch_review", Job.state.in_(DEPLOY_ACTIVE))
            return list(s.scalars(_job_scope(q, scope)))

    def latest_deploy_job(self, scope: Scope) -> Job | None:
        _require_app(scope)
        with self.Session() as s:
            q = select(Job).where(Job.type == "deploy_review")
            return s.scalars(_job_scope(q, scope).order_by(Job.created_at.desc()).limit(1)).first()

    def find_active(self, dedupe_key: str) -> Job | None:
        with self.Session() as s:
            return s.scalars(
                select(Job).where(Job.dedupe_key == dedupe_key, Job.state.in_(ACTIVE_STATES))
            ).first()

    def list_jobs(self, limit: int = 50, type_: str | None = None) -> list[Job]:
        with self.Session() as s:
            q = select(Job).order_by(Job.created_at.desc()).limit(limit)
            if type_:
                q = q.where(Job.type == type_)
            return list(s.scalars(q))

    def claim_due(self, owner: str, now: datetime | None = None) -> Job | None:
        """Atomically claim one due job. SKIP LOCKED: concurrent workers never get the same row."""
        now = now or utcnow()
        with self.Session() as s, s.begin():
            q = (
                select(Job)
                .where(Job.state.in_(ACTIVE_STATES), Job.next_run_at <= now)
                .where(or_(Job.lease_until.is_(None), Job.lease_until < now))
                .order_by(Job.next_run_at)
                .limit(1)
            )
            if self.is_pg:
                q = q.with_for_update(skip_locked=True)
            j = s.scalars(q).first()
            if j is None:
                return None
            if not self.is_pg:  # SQLite: emulate with a conditional update
                # Session.execute() is typed as Result; an UPDATE returns a CursorResult (has rowcount).
                res = cast(
                    "CursorResult[Any]",
                    s.execute(
                        update(Job)
                        .where(Job.id == j.id, or_(Job.lease_until.is_(None), Job.lease_until < now))
                        .values(lease_owner=owner, lease_until=now + LEASE)
                    ),
                )
                n = res.rowcount
                if n != 1:
                    return None
            else:
                j.lease_owner, j.lease_until = owner, now + LEASE
            s.flush()
            s.refresh(j)
            return j

    def claim_investigation(self, owner: str, lease: timedelta, now: datetime | None = None) -> Job | None:
        """Claim the oldest due queued investigation, or a running one whose lease expired (crashed runner).

        The claim counts as an attempt, so a runner that crashes mid-run still uses up the job's retries.
        """
        now = now or utcnow()
        with self.Session() as s, s.begin():
            q = (
                select(Job)
                .where(Job.type == "investigation", Job.state.in_(INVESTIGATION_ACTIVE))
                .where(or_(Job.lease_until.is_(None), Job.lease_until < now))
                .where(or_(Job.next_run_at.is_(None), Job.next_run_at <= now))
                .order_by(Job.created_at)
                .limit(CLAIM_CANDIDATES)
            )
            if self.is_pg:
                q = q.with_for_update(skip_locked=True)
            # critical before warning, then oldest first (severity lives in the flag in spec)
            j = min(s.scalars(q), key=_claim_order, default=None)
            if j is None:
                return None
            if not self.is_pg:
                res = cast(
                    "CursorResult[Any]",
                    s.execute(
                        update(Job)
                        .where(Job.id == j.id, or_(Job.lease_until.is_(None), Job.lease_until < now))
                        .values(
                            lease_owner=owner,
                            lease_until=now + lease,
                            state="running",
                            attempts=Job.attempts + 1,
                        )
                    ),
                )
                if res.rowcount != 1:
                    return None
            else:
                j.lease_owner, j.lease_until, j.state = owner, now + lease, "running"
                j.attempts += 1
            s.flush()
            s.refresh(j)
            return j

    def append_investigation_timeline(
        self,
        scope: Scope,
        fingerprint: str,
        entry: dict[str, Any],
        lookback: int = 20,
        job_id: str | None = None,
        keep_of_event: int | None = None,
    ) -> str | None:
        """Append `entry` to spec.timeline of the newest investigation of `fingerprint` in `scope`, or of
        `job_id` (still required to be in `scope` with that fingerprint); returns its id or None.

        `keep_of_event` caps entries with the same `event` (oldest dropped), so repeated signals such as
        reaction add/remove cannot grow the row without bound. Only spec is written, so a concurrent
        investigator saving state or results is not overwritten.
        """
        with self.Session() as s, s.begin():
            q = _job_scope(select(Job).where(Job.type == "investigation"), scope)
            if job_id is not None:
                q = q.where(Job.id == job_id)
            else:
                q = q.order_by(Job.created_at.desc()).limit(lookback)
            if self.is_pg:
                q = q.with_for_update(skip_locked=False)
            j = next((x for x in s.scalars(q) if (x.spec or {}).get("fingerprint") == fingerprint), None)
            if j is None:
                return None
            spec = dict(j.spec or {})
            timeline = [*spec.get("timeline", []), entry]
            if keep_of_event is not None:
                same = [i for i, e in enumerate(timeline) if e.get("event") == entry.get("event")]
                drop = set(same[: max(0, len(same) - keep_of_event)])
                timeline = [e for i, e in enumerate(timeline) if i not in drop]
            spec["timeline"] = timeline
            j.spec = spec
            return j.id

    def merge_spec(self, job_id: str, updates: dict[str, Any]) -> Job:
        """Set top-level spec keys under the row lock, keeping everything else (e.g. timeline entries
        appended concurrently)."""
        with self.Session() as s, s.begin():
            j = s.get(Job, job_id, with_for_update=self.is_pg)
            if j is None:
                raise LookupError(job_id)
            j.spec = dict(j.spec or {}) | updates
            s.flush()
            s.refresh(j)
            return j

    def running_investigations(self, scope: Scope, now: datetime | None = None) -> int:
        """Investigations in `scope` (normally the cluster) held by a live lease: the concurrency budget."""
        now = now or utcnow()
        with self.Session() as s:
            q = select(Job).where(Job.type == "investigation", Job.state == "running", Job.lease_until >= now)
            return len(list(s.scalars(_job_scope(q, scope))))

    def investigation_cost_since(self, scope: Scope, since: datetime) -> float:
        """Sum of reported costs (USD) of investigation runs in `scope` that started at or after `since`.

        Runs carry their own start time (`at`); jobs are pre-filtered to those created up to a day earlier,
        since a job's runs never start more than its timeout × attempts after it was queued.
        """
        with self.Session() as s:
            q = select(Job).where(Job.type == "investigation", Job.created_at >= since - timedelta(days=1))
            return sum(
                float(r.get("cost_usd") or 0.0)
                for j in s.scalars(_job_scope(q, scope))
                for r in j.results or []
                if r.get("at") and datetime.fromisoformat(str(r["at"])) >= since
            )

    def save(self, job: Job, release: bool = True, **changes: Any) -> Job:
        """Persist changes made by the lease owner; optionally release the lease."""
        with self.Session() as s, s.begin():
            j = s.get(Job, job.id, with_for_update=self.is_pg)
            if j is None:
                raise LookupError(job.id)
            for k, v in changes.items():
                setattr(j, k, v)
            if release:
                j.lease_owner, j.lease_until = None, None
            s.flush()
            s.refresh(j)
            return j

    def transition_if_active(self, job_id: str, new_state: str, note: str) -> bool:
        """Used by intake (supersede/rollback): only moves jobs that are still active. Keeps partial results."""
        with self.Session() as s, s.begin():
            j = s.get(Job, job_id, with_for_update=self.is_pg)
            if j is None or j.state not in DEPLOY_ACTIVE:
                return False
            j.state = new_state
            j.finished_at = utcnow()
            j.next_run_at = None
            j.error = note
            return True

    # ---------- kv ----------

    def kv_get(self, key: str) -> dict[str, Any] | None:
        with self.Session() as s:
            r = s.get(KV, key)
            return r.value if r else None

    def kv_set(self, key: str, value: dict[str, Any]) -> None:
        """Upsert (safe when two replicas create the same key at once)."""
        self.kv_update(key, lambda _old: value)

    def kv_update(
        self, key: str, fn: Callable[[dict[str, Any] | None], dict[str, Any] | None]
    ) -> dict[str, Any] | None:
        """Atomic read-modify-write of one key. `fn(old)` returns the new value, or None to leave it unchanged.

        The row is locked (`FOR UPDATE` on Postgres) for the duration; a concurrent first insert of the same key
        is retried once against the winner's row. Returns what `fn` returned.
        """
        for attempt in range(KV_INSERT_RETRIES + 1):
            try:
                with self.Session() as s, s.begin():
                    r = s.get(KV, key, with_for_update=self.is_pg)
                    new = fn(r.value if r else None)
                    if new is not None:
                        if r is None:
                            s.add(KV(key=key, value=new))
                        else:
                            r.value = new
                    return new
            except IntegrityError:
                if attempt == KV_INSERT_RETRIES:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def kv_delete(self, key: str) -> None:
        with self.Session() as s, s.begin():
            s.execute(KV.__table__.delete().where(KV.key == key))  # type: ignore[attr-defined]

    def kv_claim(self, key: str, value: dict[str, Any]) -> bool:
        """Insert `key` only if absent. Returns True for exactly one caller across all replicas (primary key)."""
        try:
            with self.Session() as s, s.begin():
                s.add(KV(key=key, value=value))
            return True
        except IntegrityError:
            return False

    def kv_delete_prefix_older(self, prefix: str, before: datetime) -> int:
        """Delete `prefix*` keys last updated before `before` (scan slots, expired cooldowns)."""
        with self.Session() as s, s.begin():
            res = s.execute(
                KV.__table__.delete().where(KV.key.startswith(prefix), KV.updated_at < before)  # type: ignore[attr-defined]
            )
            return int(cast(CursorResult[Any], res).rowcount or 0)

    # ---------- events ----------

    def upsert_event(self, **e: Any) -> None:
        with self.Session() as s, s.begin():
            r = s.get(Event, e["uid"])
            if r is None:
                s.add(Event(**e))
            else:
                r.count = max(r.count, e.get("count", 1))
                r.last_seen = max(r.last_seen, e["last_seen"])
                r.message = e.get("message", r.message)

    def events_between(
        self, scope: Scope, start: datetime, end: datetime, reasons: list[str]
    ) -> list[dict[str, Any]]:
        with self.Session() as s:
            q = select(Event).where(
                Event.last_seen >= start, Event.first_seen <= end, Event.reason.in_(reasons)
            )
            q = _event_scope(q, scope)
            return [
                {
                    "namespace": e.namespace,
                    "pod": e.name,
                    "deployment": e.deployment,
                    "reason": e.reason,
                    "message": e.message,
                    "count": e.count,
                    "first_seen": e.first_seen.isoformat(),
                    "last_seen": e.last_seen.isoformat(),
                }
                for e in s.scalars(q.order_by(Event.last_seen))
            ]

    def prune_events(self, older_than: datetime) -> int:
        with self.Session() as s, s.begin():
            return s.query(Event).filter(Event.last_seen < older_than).delete()

    # ---------- report helpers (periodic.ReportStore) ----------

    def deploy_verdicts_between(self, scope: Scope, start: datetime, end: datetime) -> list[dict[str, Any]]:
        with self.Session() as s:
            q = select(Job).where(
                Job.type == "deploy_review", Job.finished_at >= start, Job.finished_at <= end
            )
            q = _job_scope(q, scope).order_by(Job.finished_at)
            return [
                {
                    "deployment": f"{j.namespace}/{j.deployment}",
                    "new_image": j.new_image,
                    "state": j.state,
                    "verdict": j.verdict,
                    "finished_at": j.finished_at.isoformat() if j.finished_at else None,
                    "job_id": j.id,
                }
                for j in s.scalars(q)
            ]

    def investigations_between(self, scope: Scope, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Investigations created in [start, end] in `scope`, oldest first, with their outcome and total cost."""
        with self.Session() as s:
            q = select(Job).where(Job.type == "investigation", Job.created_at >= start, Job.created_at <= end)
            q = _job_scope(q, scope).order_by(Job.created_at)
            rows = []
            for j in s.scalars(q):
                flag = (j.spec or {}).get("flag") or {}
                rows.append({
                    "app": f"{j.namespace}/{j.app}" if j.app else (j.namespace or "cluster"),
                    "namespace": j.namespace,
                    "trigger": flag.get("trigger"),
                    "severity": flag.get("severity", "warning"),
                    "state": j.state,
                    "runs": len(j.results or []),
                    "cost_usd": round(sum(float(r.get("cost_usd") or 0) for r in j.results or []), 4),
                    "follow_up": bool((j.spec or {}).get("follow_up")),
                    "created_at": j.created_at.isoformat(),
                    "job_id": j.id,
                })  # fmt: skip
            return rows

    def current_version_since(self, scope: Scope) -> datetime | None:
        j = self.latest_deploy_job(scope)
        if j and j.state != "rolled_back":
            return j.rollout_completed_at or j.sync_at or j.created_at
        return None

    def count_jobs(self) -> dict[str, int]:
        with self.Session() as s:
            return {
                f"{t}:{st}": n
                for t, st, n in s.execute(
                    select(Job.type, Job.state, func.count()).group_by(Job.type, Job.state)
                )
            }
