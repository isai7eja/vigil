"""Real Slack posting (chat.postMessage) for investigation messages.

Off unless `slack.post_investigations` is on and the bot token env var is set, so dev and tests never post by
accident. The `ts` Slack returns is what replies and reactions refer to, so the caller records it.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from deploy_impact.config import Config

log = logging.getLogger(__name__)


class SlackPostError(RuntimeError):
    """Slack refused or failed a post (the error is stored on the job; the artifact is still written)."""


def poster_enabled(cfg: Config) -> bool:
    return cfg.slack.post_investigations and bool(os.environ.get(cfg.slack.bot_token_env))


def channel_override(cfg: Config) -> str | None:
    """A fixed channel for every post (a test channel), when posting is enabled."""
    return os.environ.get(cfg.slack.channel_env) or None if poster_enabled(cfg) else None


def post(cfg: Config, msg: dict[str, Any]) -> tuple[str, str]:
    """Post a rendered Block Kit message; returns (channel id, ts) as Slack assigned them."""
    token = os.environ[cfg.slack.bot_token_env]
    body = {k: msg[k] for k in ("channel", "text", "blocks", "thread_ts") if msg.get(k)}
    try:
        r = httpx.post(f"{cfg.slack.api_url}/chat.postMessage", json=body, timeout=cfg.slack.timeout_s,
                       headers={"Authorization": f"Bearer {token}"})  # fmt: skip
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise SlackPostError(f"chat.postMessage failed: {e!r}") from e
    if not data.get("ok"):
        raise SlackPostError(f"chat.postMessage refused: {data.get('error')}")
    log.info("posted to Slack %s ts %s", data["channel"], data["ts"])
    return str(data["channel"]), str(data["ts"])
