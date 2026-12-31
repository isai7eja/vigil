"""Per-app overrides from Deployment annotations (plan 2.6).

Parsed and validated like config. An invalid value is logged and ignored (the rest still applies), so a typo
in one annotation never stops reviews of that app.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable

from pydantic import BaseModel, Field

from deploy_impact.config import parse_duration

log = logging.getLogger(__name__)
PREFIX = "deploy-impact/"
SLACK_CHANNEL = re.compile(r"^#[a-z0-9][a-z0-9._-]{0,79}$")
OWNER = re.compile(r"^@?[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
REPO = re.compile(r"^(https?://)?(www\.)?github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(\.git)?/?$")
TRUE, FALSE = {"true", "yes", "1"}, {"false", "no", "0"}


class AppOverrides(BaseModel):
    exclude: bool = False
    slack_channel: str | None = None
    checkpoints: list[str] | None = None
    min_requests: int | None = None
    owners: list[str] = Field(default_factory=list)
    repo: str | None = None  # "org/name" on GitHub
    investigations: bool = True
    errors: list[str] = Field(default_factory=list)


def _bool(v: str) -> bool:
    s = v.strip().lower()
    if s in TRUE:
        return True
    if s in FALSE:
        return False
    raise ValueError("expected true or false")


def _checkpoints(v: str) -> list[str]:
    parts = [p.strip() for p in v.split(",") if p.strip()]
    if not parts:
        raise ValueError("expected a comma-separated list like 15m,1h")
    secs = [parse_duration(p) for p in parts]
    if secs != sorted(set(secs)):
        raise ValueError("checkpoints must be strictly increasing")
    return parts


def _min_requests(v: str) -> int:
    n = int(v.strip())
    if n < 0:
        raise ValueError("must be ≥ 0")
    return n


def _slack(v: str) -> str:
    if not SLACK_CHANNEL.match(v.strip()):
        raise ValueError("expected a channel like #payments-alerts")
    return v.strip()


def _owners(v: str) -> list[str]:
    owners = [o.strip() for o in v.split(",") if o.strip()]
    bad = [o for o in owners if not OWNER.match(o)]
    if bad or not owners:
        raise ValueError(f"invalid owner(s) {bad}")
    return owners


def _repo(v: str) -> str:
    m = REPO.match(v.strip())
    if not m:
        raise ValueError("expected github.com/org/name")
    return m.group("repo")


PARSERS = {
    "exclude": ("exclude", _bool),
    "slack-channel": ("slack_channel", _slack),
    "checkpoints": ("checkpoints", _checkpoints),
    "min-requests": ("min_requests", _min_requests),
    "owners": ("owners", _owners),
    "repo": ("repo", _repo),
    "investigations": ("investigations", _bool),
}


def parse_annotations(annotations: dict[str, str] | None, where: str = "") -> AppOverrides:
    """Read `deploy-impact/*` annotations. Invalid or unknown ones are listed in `errors` and logged."""
    values: dict[str, object] = {}
    errors: list[str] = []
    for key, raw in (annotations or {}).items():
        if not key.startswith(PREFIX):
            continue
        name = key[len(PREFIX) :]
        if name not in PARSERS:
            errors.append(f"{key}: unknown annotation (known: {', '.join(sorted(PARSERS))})")
            continue
        field, parse = PARSERS[name]
        try:
            values[field] = parse(raw)
        except ValueError as e:
            errors.append(f"{key}={raw!r}: {e}; ignored")
    for err in errors:
        log.warning("annotation on %s: %s", where or "deployment", err)
    return AppOverrides.model_validate(values | {"errors": errors})


class AppDirectory:
    """App name and annotation overrides per Deployment, from one cluster-wide list (cached `ttl_s`).

    App = Deployment name (decision 0013). `lister` returns {(namespace, deployment): annotations}; the
    default lists Deployments through the Kubernetes API.
    """

    def __init__(
        self, lister: Callable[[], dict[tuple[str, str], dict[str, str]]] | None = None, ttl_s: float = 300
    ):
        self.lister = lister or _list_deployment_annotations
        self.ttl_s = ttl_s
        self._cache: dict[tuple[str, str], AppOverrides] = {}
        self._at = -1e18

    def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._at < self.ttl_s:
            return
        try:
            raw = self.lister()
        except Exception:  # keep the previous view; annotations are optional
            log.exception("listing Deployment annotations failed; keeping previous overrides")
            return
        self._cache = {k: parse_annotations(v, f"{k[0]}/{k[1]}") for k, v in raw.items()}
        self._at = now

    def app_of(self, namespace: str, deployment: str) -> str:
        return deployment

    def overrides_of(self, namespace: str, app: str) -> AppOverrides:
        self._refresh()
        return self._cache.get((namespace, app)) or AppOverrides()


def _list_deployment_annotations() -> dict[tuple[str, str], dict[str, str]]:
    from kubernetes import client

    out: dict[tuple[str, str], dict[str, str]] = {}
    for d in client.AppsV1Api().list_deployment_for_all_namespaces().items:
        md = d.metadata
        if md and md.namespace and md.name:
            out[(md.namespace, md.name)] = dict(md.annotations or {})
    return out
