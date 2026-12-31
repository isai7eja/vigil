"""Flag intake: every flag (detector scan, deploy review, Alertmanager) goes through one dedupe point.

Rules, in this order:
- namespace in `exclude_namespaces` (names or globs) → dropped (`excluded`), not even the digest;
- app annotated `exclude` or `investigations: "false"` → recorded, not dispatched (`not_enabled`);
- triggers not listed in `investigations.triggers`, or investigations disabled → recorded, not dispatched;
- same fingerprint (cluster, namespace, app, family) within `cooldown_per_fingerprint` → deduped;
- `max_per_hour` accepted flags per cluster → further flags are rate-limited (recorded, not dispatched);
- severity `info` → appended to the day's digest artifact, never an investigation.
Accepted flags are written to the artifact store; `on_accept` turns them into investigation jobs. A deduped flag
is passed to `on_dedupe` so it can be attached to the open investigation's timeline.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.config import Config, parse_duration
from deploy_impact.detector.flags import Flag
from deploy_impact.scope import Scope

log = logging.getLogger(__name__)
Outcome = Literal["accepted", "deduped", "rate_limited", "not_enabled", "excluded", "digest"]
DIGEST_JOB = "_digest"


def digest_key(day: datetime) -> str:
    """Artifact key of one day's info flags (cluster scope, kind `investigations`)."""
    return f"{DIGEST_JOB}/{day.strftime('%Y-%m-%d')}"


class KVStore(Protocol):
    def kv_update(
        self, key: str, fn: Callable[[dict[str, Any] | None], dict[str, Any] | None]
    ) -> dict[str, Any] | None: ...


class FlagDispatcher:
    """Dedupes and rate-limits flags.

    Args:
        cfg_fn: returns the current config (hot reload).
        kv: key-value store for per-fingerprint cooldown and the hourly counter.
        artifacts: where accepted flags are written (`investigations/<fingerprint>-<ts>/flag.json`).
        on_accept: optional callback for accepted flags (creates the investigation job).
        on_dedupe: optional callback for deduped flags (attach them to the open investigation).
    """

    def __init__(
        self,
        cfg_fn: Callable[[], Config],
        kv: KVStore,
        artifacts: ArtifactStore | None = None,
        on_accept: Callable[[Flag, str | None], None] | None = None,
        app_allows: Callable[[Flag], bool] | None = None,
        on_dedupe: Callable[[Flag], None] | None = None,
    ):
        self.cfg_fn, self.kv, self.artifacts, self.on_accept = cfg_fn, kv, artifacts, on_accept
        self.on_dedupe = on_dedupe
        self.app_allows = app_allows  # deploy-impact/investigations annotation

    def submit(self, flag: Flag, now: datetime) -> Outcome:
        cfg = self.cfg_fn()
        inv = cfg.investigations
        fp = flag.fingerprint
        ns = flag.scope.namespace
        if ns and cfg.namespace_excluded(ns):  # alerts reach us for every namespace; exclusion still wins
            log.info("flag %s (%s) dropped: namespace %s is excluded", fp, flag.trigger, ns)
            return "excluded"
        if (
            not inv.enabled
            or flag.trigger not in inv.triggers
            or (self.app_allows and not self.app_allows(flag))
        ):
            log.info("flag %s (%s) recorded; trigger not enabled for investigation", fp, flag.trigger)
            return "not_enabled"
        if flag.severity == "info":
            if self.artifacts is not None:  # cluster-level: the daily digest report reads one place per day
                self.artifacts.write_json(Scope(cluster=flag.scope.cluster), "investigations",
                                          digest_key(now), f"{fp}-{now.strftime('%H%M%S%f')}.json",
                                          flag.model_dump(mode="json") | {"fingerprint": fp})  # fmt: skip
            log.info("flag %s (info) added to the daily digest", fp)
            return "digest"
        key = f"flag:{fp}"
        cooldown = timedelta(seconds=parse_duration(inv.cooldown_per_fingerprint))
        claim = {"accepted_at": now.isoformat(), "trigger": flag.trigger, "source": flag.source, "deduped": 0}
        prev: dict[str, Any] | None = None

        def take(old: dict[str, Any] | None) -> dict[str, Any] | None:
            nonlocal prev
            prev = old
            if old and now - datetime.fromisoformat(str(old["accepted_at"])) < cooldown:
                return old | {"deduped": int(old.get("deduped", 0)) + 1, "last_seen": now.isoformat()}
            return claim

        # One atomic claim per fingerprint: two replicas submitting at once get exactly one "accepted".
        if self.kv.kv_update(key, take) is not claim:
            log.info("flag %s deduped (cooldown %s)", fp, inv.cooldown_per_fingerprint)
            if self.on_dedupe is not None:
                self.on_dedupe(flag)
            return "deduped"
        hour_key = f"flags-hour:{flag.scope.cluster}:{now.strftime('%Y%m%dT%H')}"

        def count_one(old: dict[str, Any] | None) -> dict[str, Any] | None:
            n = int((old or {}).get("count", 0))
            return {"count": n + 1} if n < inv.max_per_hour else None

        if self.kv.kv_update(hour_key, count_one) is None:
            self.kv.kv_update(
                key, lambda _cur: prev or {"accepted_at": "1970-01-01T00:00:00+00:00", "deduped": 0}
            )
            log.warning("flag %s rate-limited (max %s accepted per hour)", fp, inv.max_per_hour)
            return "rate_limited"
        ref = None
        if self.artifacts is not None:
            ref = self.artifacts.write_json(
                flag.scope,
                "investigations",
                f"{fp}-{now.strftime('%Y%m%dT%H%M%SZ')}",
                "flag.json",
                flag.model_dump(mode="json") | {"fingerprint": fp},
            )
            self.kv.kv_update(key, lambda cur: (cur or claim) | {"artifact": ref})
        log.info("flag %s accepted: %s", fp, flag.summary)
        if self.on_accept is not None:
            self.on_accept(flag, ref)
        return "accepted"
