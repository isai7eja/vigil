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
    def kv_get(self, key: str) -> dict[str, Any] | None: ...
    def kv_set(self, key: str, value: dict[str, Any]) -> None: ...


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
        last = self.kv.kv_get(key)
        cooldown = timedelta(seconds=parse_duration(inv.cooldown_per_fingerprint))
        if last and now - datetime.fromisoformat(str(last["accepted_at"])) < cooldown:
            self.kv.kv_set(
                key, last | {"deduped": int(last.get("deduped", 0)) + 1, "last_seen": now.isoformat()}
            )
            log.info(
                "flag %s deduped (cooldown %s, first accepted %s)",
                fp,
                inv.cooldown_per_fingerprint,
                last["accepted_at"],
            )
            return "deduped"
        hour_key = f"flags-hour:{flag.scope.cluster}:{now.strftime('%Y%m%dT%H')}"
        count = int((self.kv.kv_get(hour_key) or {}).get("count", 0))
        if count >= inv.max_per_hour:
            log.warning("flag %s rate-limited (%s accepted this hour, max %s)", fp, count, inv.max_per_hour)
            return "rate_limited"
        self.kv.kv_set(hour_key, {"count": count + 1})
        ref = None
        if self.artifacts is not None:
            ref = self.artifacts.write_json(
                flag.scope,
                "investigations",
                f"{fp}-{now.strftime('%Y%m%dT%H%M%SZ')}",
                "flag.json",
                flag.model_dump(mode="json") | {"fingerprint": fp},
            )
        self.kv.kv_set(
            key,
            {
                "accepted_at": now.isoformat(),
                "trigger": flag.trigger,
                "source": flag.source,
                "artifact": ref,
                "deduped": 0,
            },
        )
        log.info("flag %s accepted: %s", fp, flag.summary)
        if self.on_accept is not None:
            self.on_accept(flag, ref)
        return "accepted"
