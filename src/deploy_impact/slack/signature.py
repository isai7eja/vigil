"""Slack request signing (v0): HMAC-SHA256 over `v0:{timestamp}:{raw body}` with the app's signing secret."""

from __future__ import annotations

import hashlib
import hmac


class SlackAuthError(PermissionError):
    """Missing, stale or wrong Slack signature."""


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The `X-Slack-Signature` value Slack sends for this body (also used by the dev simulator)."""
    mac = hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256)
    return "v0=" + mac.hexdigest()


def verify(
    secret: str, timestamp: str | None, signature: str | None, body: bytes, now: float, max_age_s: int
) -> None:
    """Raise SlackAuthError unless the request is signed with `secret` and no older than `max_age_s`."""
    if not timestamp or not signature:
        raise SlackAuthError("missing Slack signature headers")
    try:
        ts = int(timestamp)
    except ValueError:
        raise SlackAuthError("bad Slack timestamp") from None
    if abs(now - ts) > max_age_s:
        raise SlackAuthError("stale Slack request (possible replay)")
    # bytes, not str: compare_digest refuses non-ASCII str, and headers can carry any latin-1 text
    if not hmac.compare_digest(sign(secret, timestamp, body).encode(), signature.encode()):
        raise SlackAuthError("bad Slack signature")
