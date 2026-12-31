"""Scope = cluster → namespace → app. Every stored record, artifact, script and profile carries one (plan 2.8)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator

_SAFE = re.compile(r"^[a-z0-9]([a-z0-9._-]{0,251}[a-z0-9])?$")
CLUSTER_WIDE = "_cluster"


class Scope(BaseModel):
    """A cluster, optionally narrowed to a namespace and an app (Argo Application, else Deployment name).

    Raises:
        ValueError: if a part is not a valid DNS-1123-style name, so a scope can never escape the artifact root.
    """

    model_config = ConfigDict(frozen=True)

    cluster: str
    namespace: str | None = None
    app: str | None = None

    @field_validator("cluster", "namespace", "app")
    @classmethod
    def _safe(cls, v: str | None) -> str | None:
        if v is not None and not _SAFE.match(v):
            raise ValueError(f"invalid scope part {v!r}")
        return v

    @field_validator("app")
    @classmethod
    def _app_needs_namespace(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is not None and not info.data.get("namespace"):
            raise ValueError("an app scope needs a namespace")
        return v

    @property
    def is_cluster_wide(self) -> bool:
        return self.namespace is None

    def path_parts(self) -> list[str]:
        """Directory parts for the artifact layout: {cluster}/_cluster or {cluster}/{namespace}/{app}."""
        if self.namespace is None:
            return [self.cluster, CLUSTER_WIDE]
        return [self.cluster, self.namespace, self.app or CLUSTER_WIDE]

    def contains(self, other: Scope) -> bool:
        """True if `other` is this scope or narrower (used for scope checks in agent tools)."""
        if self.cluster != other.cluster:
            return False
        if self.namespace is None:
            return True
        if self.namespace != other.namespace:
            return False
        return self.app is None or self.app == other.app

    def __str__(self) -> str:
        return "/".join(p for p in (self.cluster, self.namespace, self.app) if p)
