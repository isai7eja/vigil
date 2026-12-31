"""Slack threads ↔ investigations, and what replies and reactions in those threads do.

- Every published message is recorded twice: `slack-message:{channel}:{ts}` → the job that message shows
  (reactions), and `slack-thread:{channel}:{root ts}` → the latest job in that thread (replies continue from
  the latest answer).
- A human reply in a known thread → one queued follow-up investigation (same scope, previous findings in the
  brief), at most `slack.max_follow_ups_per_thread` per thread. Bot messages, edits and joins are ignored.
- A reaction on the investigation message → a vote per (job, user, helpful|not_helpful), counted per
  fingerprint (`feedback:{fingerprint}`) and noted on the investigation's timeline. Removing it takes it back;
  the same user reacting 👍 and ✅ is one vote.
- Slack retries deliveries; each `event_id` that changes state is handled once. If handling fails, the claim
  is released so Slack's retry is not mistaken for a duplicate.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from deploy_impact.artifacts.store import RetentionDays
from deploy_impact.config import Config
from deploy_impact.scope import Scope
from deploy_impact.store.db import Job, Store

log = logging.getLogger(__name__)
Outcome = Literal[
    "follow_up_queued", "feedback_recorded", "duplicate", "ignored", "limit_reached", "no_change"
]
PREFIXES = ("slack-message:", "slack-thread:", "slack-follow-ups:", "feedback:")
SKIN_TONE = re.compile(r"::skin-tone-\d$")
# Slack escapes exactly these three in message text; undone here so the Block Kit escaper sees plain text
SLACK_ENTITIES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))


class _SlackModel(BaseModel):
    model_config = ConfigDict(extra="ignore")  # Slack adds fields over time; only these are relied on


class SlackEnvelope(_SlackModel):
    """Outer Events API request: `url_verification` or `event_callback`."""

    type: str
    challenge: str | None = None
    event_id: str | None = None
    event: dict[str, Any] | None = None


class MessageEvent(_SlackModel):
    """A channel message; only human replies inside a thread we started matter."""

    type: Literal["message"]
    channel: str
    ts: str
    thread_ts: str | None = None
    text: str = ""
    user: str | None = None
    subtype: str | None = None
    bot_id: str | None = None


class ReactionItem(_SlackModel):
    """What a reaction was put on (we only count reactions on messages we posted)."""

    type: str
    channel: str = ""
    ts: str = ""


class ReactionEvent(_SlackModel):
    """An emoji added to or removed from an item."""

    type: Literal["reaction_added", "reaction_removed"]
    user: str
    reaction: str
    item: ReactionItem


class MessageRecord(_SlackModel):
    """kv value for a published message or a thread root."""

    job_id: str
    cluster: str
    fingerprint: str


class Vote(_SlackModel):
    """One user's helpful or not-helpful vote on one job, with the reactions that make it up."""

    job_id: str
    user: str
    kind: Literal["helpful", "not_helpful"]
    reactions: list[str]
    at: str


class FeedbackRecord(_SlackModel):
    """kv value `feedback:{fingerprint}`: current votes (newest last); counts are derived from them."""

    votes: list[Vote] = Field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {k: sum(1 for v in self.votes if v.kind == k) for k in ("helpful", "not_helpful")}


def _key(kind: str, channel: str, ts: str) -> str:
    return f"slack-{kind}:{channel}:{ts}"


def record_message(
    store: Store, job: Job, channel: str, ts: str, thread_ts: str | None = None, answered: bool = True
) -> None:
    """Remember a published message: its ts → this job (reactions). If it `answered` (it has findings or
    proved there were none), its thread root → this job as the thread's latest, so the next reply continues
    from the latest real answer rather than from a failed or refused run."""
    fp = (job.spec or {}).get("fingerprint")
    if not fp:
        raise ValueError(f"investigation {job.id} has no fingerprint; its Slack thread cannot be tracked")
    entry = MessageRecord(job_id=job.id, cluster=job.cluster, fingerprint=fp).model_dump()
    store.kv_update(_key("message", channel, ts), lambda _old: entry)
    if answered or thread_ts is None:
        store.kv_update(_key("thread", channel, thread_ts or ts), lambda _old: entry)


def find_thread(store: Store, channel: str, root_ts: str) -> MessageRecord | None:
    """The latest investigation answered in the thread rooted at `root_ts`, if it is one of ours."""
    raw = store.kv_get(_key("thread", channel, root_ts))
    return MessageRecord.model_validate(raw) if raw else None


def find_message(store: Store, channel: str, ts: str) -> MessageRecord | None:
    """The investigation that message `ts` shows, if we posted it."""
    raw = store.kv_get(_key("message", channel, ts))
    return MessageRecord.model_validate(raw) if raw else None


def feedback_of(store: Store, fingerprint: str) -> dict[str, int] | None:
    """Vote counts for one fingerprint (put into later briefs as context; who voted is not passed on)."""
    raw = store.kv_get(f"feedback:{fingerprint}")
    return FeedbackRecord.model_validate(raw).counts() if raw else None


def prune(cfg: Config, store: Store, now: datetime) -> int:
    """Housekeeping: forget handled event ids after `slack.event_keep_s`; thread maps and votes once untouched
    for as long as investigations are kept."""
    days = RetentionDays(**cfg.artifacts.retention_days).investigations
    n = store.kv_delete_prefix_older("slack-event:", now - timedelta(seconds=cfg.slack.event_keep_s))
    return n + sum(store.kv_delete_prefix_older(p, now - timedelta(days=days)) for p in PREFIXES)


def handle_event(cfg: Config, store: Store, envelope: SlackEnvelope, now: datetime) -> Outcome:
    """One `event_callback` from the Slack Events API (signature already verified).

    Returns `follow_up_queued` / `feedback_recorded` when state changed, `duplicate` for a redelivered event,
    `limit_reached` when the thread used up its follow-ups, `no_change` for a reaction that changes no vote,
    and `ignored` for everything that is not ours to handle. Store errors are re-raised after the event's
    claim is released, so the api answers 500 and Slack's retry is processed.
    """
    ev = envelope.event or {}
    if not envelope.event_id:
        return "ignored"
    try:
        if ev.get("type") == "message":
            return _on_reply(cfg, store, MessageEvent.model_validate(ev), envelope.event_id, now)
        if ev.get("type") in ("reaction_added", "reaction_removed"):
            return _on_reaction(cfg, store, ReactionEvent.model_validate(ev), envelope.event_id, now)
    except ValidationError as e:
        log.warning("slack event %s (%s) has an unexpected shape: %s", envelope.event_id, ev.get("type"), e)
    return "ignored"


def _claim(store: Store, event_id: str, now: datetime) -> bool:
    fresh = {"at": now.isoformat()}
    return store.kv_update(f"slack-event:{event_id}", lambda old: None if old else fresh) is fresh


def _once(store: Store, event_id: str, now: datetime, act: Callable[[], Outcome]) -> Outcome:
    """Run `act` once per event id; a failure releases the claim so Slack's retry gets another try."""
    if not _claim(store, event_id, now):
        return "duplicate"
    try:
        return act()
    except Exception:
        log.warning("slack event %s failed; claim released so Slack's retry is processed", event_id)
        store.kv_delete(f"slack-event:{event_id}")
        raise


def _job(cfg: Config, store: Store, rec: MessageRecord | None) -> Job | None:
    if rec is None or rec.cluster != cfg.cluster:  # one instance per cluster: other clusters' threads
        return None
    job = store.get(rec.job_id)
    if job is None or job.cluster != cfg.cluster or job.type != "investigation":
        return None
    return job


def _plain(text: str) -> str:
    for entity, char in SLACK_ENTITIES:
        text = text.replace(entity, char)
    return text


def _on_reply(cfg: Config, store: Store, ev: MessageEvent, event_id: str, now: datetime) -> Outcome:
    if ev.subtype or ev.bot_id or not ev.thread_ts or ev.thread_ts == ev.ts or not ev.text.strip():
        return "ignored"  # edits, joins, bot posts (our own replies), top-level messages, empty text
    thread_ts = ev.thread_ts
    parent = _job(cfg, store, find_thread(store, ev.channel, thread_ts))
    if parent is None:
        return "ignored"
    scope = Scope.model_validate(parent.scope)
    slots = f"slack-follow-ups:{ev.channel}:{thread_ts}"
    limit = cfg.slack.max_follow_ups_per_thread

    def take(old: dict[str, Any] | None) -> dict[str, Any] | None:
        n = int((old or {}).get("count", 0))
        return {"count": n + 1} if n < limit else None

    def give_back() -> None:
        store.kv_update(slots, lambda old: {"count": max(0, int((old or {}).get("count", 1)) - 1)})

    def act() -> Outcome:
        if store.kv_update(slots, take) is None:
            log.info(
                "investigation %s (%s): thread reached %d follow-ups; reply ignored", parent.id, scope, limit
            )
            return "limit_reached"
        try:
            question = _plain(ev.text)[: cfg.slack.max_question_chars]
            job = enqueue_follow_up(store, parent, question, ev.user or "unknown", event_id,
                                    {"channel": ev.channel, "thread_ts": thread_ts}, now)  # fmt: skip
        except Exception:
            give_back()
            raise
        if job is None:  # the same event inserted by a concurrent delivery
            give_back()
            return "duplicate"
        log.info("investigation %s (%s): follow-up %s queued from Slack", parent.id, scope, job.id)
        return "follow_up_queued"

    return _once(store, event_id, now, act)


def _kind(cfg: Config, reaction: str) -> Literal["helpful", "not_helpful"] | None:
    name = SKIN_TONE.sub("", reaction)  # "+1::skin-tone-3" is still +1
    if name in cfg.slack.positive_reactions:
        return "helpful"
    if name in cfg.slack.negative_reactions:
        return "not_helpful"
    return None


def _on_reaction(cfg: Config, store: Store, ev: ReactionEvent, event_id: str, now: datetime) -> Outcome:
    kind = _kind(cfg, ev.reaction)
    if ev.item.type != "message" or kind is None:
        return "ignored"
    rec = find_message(store, ev.item.channel, ev.item.ts)
    job = _job(cfg, store, rec)
    if job is None or rec is None:
        return "ignored"
    scope, added = Scope.model_validate(job.scope), ev.type == "reaction_added"
    keep = cfg.slack.feedback_history
    changed: list[int] = []  # vote change of this event: +1 vote appeared, -1 disappeared, 0 same vote

    def vote(old: dict[str, Any] | None) -> dict[str, Any] | None:
        fb = FeedbackRecord.model_validate(old or {})
        mine = next((v for v in fb.votes if (v.job_id, v.user, v.kind) == (job.id, ev.user, kind)), None)
        held = set(mine.reactions if mine else [])
        now_held = held | {ev.reaction} if added else held - {ev.reaction}
        changed[:] = [int(bool(now_held)) - int(bool(held))] if now_held != held else []
        if now_held == held:
            return None
        rest = [v for v in fb.votes if v is not mine]
        if now_held:
            rest.append(
                Vote(job_id=job.id, user=ev.user, kind=kind, reactions=sorted(now_held), at=now.isoformat())
            )
        return FeedbackRecord(votes=rest[-keep:]).model_dump()

    def act() -> Outcome:
        store.kv_update(f"feedback:{rec.fingerprint}", vote)
        if not changed:
            return "no_change"
        # vote_change sums to feedback_of's counts; reaction_change is the raw add/remove
        entry = {"event": "feedback", "at": now.isoformat(), "kind": kind, "reaction": ev.reaction,
                 "reaction_change": 1 if added else -1, "vote_change": changed[0]}  # fmt: skip
        if store.append_investigation_timeline(scope, rec.fingerprint, entry, job_id=job.id,
                                               keep_of_event=keep) is None:  # fmt: skip
            log.warning(
                "investigation %s (%s): feedback not added to its timeline (job gone?)", job.id, scope
            )
        log.info("investigation %s (%s): feedback %s, vote %+d", job.id, scope, kind, changed[0])
        return "feedback_recorded"

    return _once(store, event_id, now, act)


def enqueue_follow_up(
    store: Store,
    parent: Job,
    question: str,
    asked_by: str,
    event_id: str,
    slack: dict[str, str],
    now: datetime,
) -> Job | None:
    """A Slack thread reply → a queued follow-up investigation of the same scope and fingerprint.

    The question is stored as given; the brief marks it as context, and the validator never takes numbers
    from it. Duplicate deliveries of the same Slack event create one job (None for the later ones).
    """
    spec = parent.spec or {}
    fp = str(spec["fingerprint"])
    job = store.insert_job(
        type="investigation",
        dedupe_key=f"investigation-follow-up:{parent.id}:{event_id}",
        state="queued",
        scope=parent.scope,
        cluster=parent.cluster,
        namespace=parent.namespace,
        app=parent.app,
        deployment=parent.deployment,
        source="slack",
        spec={
            "flag": spec.get("flag"),
            "fingerprint": fp,
            "flag_ref": spec.get("flag_ref"),
            "follow_up": {"parent_job_id": parent.id, "question": question, "asked_by": asked_by},
            "slack": slack,
            "timeline": [
                {
                    "event": "follow_up",
                    "at": now.isoformat(),
                    "asked_by": asked_by,
                    "parent_job_id": parent.id,
                }
            ],
        },
        next_run_at=now,
    )
    if job is not None:  # best effort: the follow-up exists now, so nothing after this may raise
        entry = {"event": "follow_up_requested", "at": now.isoformat(), "follow_up_job_id": job.id}
        scope = Scope.model_validate(parent.scope)
        try:
            noted = store.append_investigation_timeline(scope, fp, entry, job_id=parent.id)
        except Exception:
            log.exception(
                "investigation %s (%s): follow-up %s not noted on its timeline", parent.id, scope, job.id
            )
        else:
            if noted is None:
                log.warning(
                    "investigation %s (%s): follow-up %s not noted (job gone?)", parent.id, scope, job.id
                )
    return job
