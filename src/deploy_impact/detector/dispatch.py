"""Flag intake: every flag (detector scan, deploy review, Alertmanager) goes through one dedupe point.

Rules (plan 2.7 / Phase 7.8):
- triggers not listed in `investigations.triggers`, or investigations disabled → recorded, not dispatched;
- same fingerprint (cluster, namespace, app, family) within `cooldown_per_fingerprint` → deduped;
- `max_per_hour` accepted flags per cluster → further flags are rate-limited (recorded, not dispatched).
Accepted flags are written to the artifact store; Phase 8 turns them into investigation jobs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.config import Config, parse_duration
from deploy_impact.detector.flags import Flag

log = logging.getLogger(__name__)
Outcome = Literal["accepted", "deduped", "rate_limited", "not_enabled"]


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
        on_accept: optional callback for accepted flags (Phase 8: create the investigation job).
    """

    def __init__(
        self,
        cfg_fn: Callable[[], Config],
        kv: KVStore,
        artifacts: ArtifactStore | None = None,
        on_accept: Callable[[Flag, str | None], None] | None = None,
        app_allows: Callable[[Flag], bool] | None = None,
    ):
        self.cfg_fn, self.kv, self.artifacts, self.on_accept = cfg_fn, kv, artifacts, on_accept
        self.app_allows = app_allows  # deploy-impact/investigations annotation

    def submit(self, flag: Flag, now: datetime) -> Outcome:
        cfg = self.cfg_fn()
        inv = cfg.investigations
        fp = flag.fingerprint
        if (
            not inv.enabled
            or flag.trigger not in inv.triggers
            or (self.app_allows and not self.app_allows(flag))
        ):
            log.info("flag %s (%s) recorded; trigger not enabled for investigation", fp, flag.trigger)
            return "not_enabled"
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
