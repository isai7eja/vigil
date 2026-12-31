"""Kubernetes events behind one interface (plan 2.15, D24).

`KfuseEventSource` when Kfuse holds this cluster's Kubernetes events, else `CollectorEventSource` (our
fallback collector's rows in Postgres). Both return `K8sEvent`, so checks and agent tools do not depend on
the source. `select_event_source` makes the choice at startup and hourly (discovery).

Kfuse: no endpoint was reachable while this was built. The request/response shape below is an assumption
kept in one place (`KfuseEventSource._request` / `_parse`) and tested with a hand-written fixture
(decision 0016); verify it against a real Kfuse before enabling `events.source: kfuse`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel

from deploy_impact.config import Config
from deploy_impact.scope import Scope

log = logging.getLogger(__name__)
DISCOVERY_LOOKBACK = timedelta(hours=24)
KFUSE_TIMEOUT_S = 15.0


class K8sEvent(BaseModel):
    cluster: str
    namespace: str
    kind: str
    pod: str
    deployment: str | None
    reason: str
    type: str = "Normal"
    message: str = ""
    count: int = 1
    first_seen: datetime
    last_seen: datetime

    def as_row(self) -> dict[str, Any]:
        """Dict form used in analyzer JSON (same keys as before the interface existed)."""
        return {
            "namespace": self.namespace,
            "pod": self.pod,
            "deployment": self.deployment,
            "reason": self.reason,
            "message": self.message,
            "count": self.count,
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
        }


class EventSource(Protocol):
    name: str

    def events(self, scope: Scope, start: datetime, end: datetime, reasons: list[str]) -> list[K8sEvent]: ...


class EventRows(Protocol):
    def events_between(
        self, scope: Scope, start: datetime, end: datetime, reasons: list[str]
    ) -> list[dict[str, Any]]: ...


class CollectorEventSource:
    """Events stored by our fallback collector (Postgres)."""

    name = "collector"

    def __init__(self, store: EventRows):
        self.store = store

    def events(self, scope: Scope, start: datetime, end: datetime, reasons: list[str]) -> list[K8sEvent]:
        return [
            K8sEvent(
                cluster=scope.cluster,
                namespace=r["namespace"],
                kind="Pod",
                pod=r["pod"],
                deployment=r.get("deployment"),
                reason=r["reason"],
                message=r.get("message") or "",
                count=r.get("count") or 1,
                first_seen=datetime.fromisoformat(r["first_seen"]),
                last_seen=datetime.fromisoformat(r["last_seen"]),
            )
            for r in self.store.events_between(scope, start, end, reasons)
        ]


class KfuseEventSource:
    """Kubernetes events from Kfuse's query API.

    Args:
        url: Kfuse base URL; `events_path` is appended.
        owner_of: (namespace, pod) → Deployment via ownerReferences (pods of finished rollouts may be gone;
            then the event's own `deployment` label is used, never a pod-name prefix).
        client: injectable httpx client (tests use a MockTransport replaying recorded responses).
    """

    name = "kfuse"

    def __init__(
        self,
        url: str,
        events_path: str,
        token: str | None,
        owner_of: Callable[[str, str], str | None] | None = None,
        client: httpx.Client | None = None,
    ):
        self.url, self.path, self.owner_of = url.rstrip("/"), events_path, owner_of
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client = client or httpx.Client(timeout=KFUSE_TIMEOUT_S, headers=headers, trust_env=False)

    def _request(self, scope: Scope, start: datetime, end: datetime, reasons: list[str]) -> dict[str, Any]:
        body = {
            "filters": {"cluster": scope.cluster, "namespace": scope.namespace, "reason": reasons},
            "start": start.astimezone(UTC).isoformat(),
            "end": end.astimezone(UTC).isoformat(),
            "limit": 1000,
        }
        r = self.client.post(f"{self.url}{self.path}", json=body)
        r.raise_for_status()
        out: dict[str, Any] = r.json()
        return out

    def _parse(self, scope: Scope, raw: dict[str, Any]) -> list[K8sEvent]:
        out = []
        for e in raw.get("events", []):
            obj = e.get("involvedObject") or {}
            ns, pod = obj.get("namespace") or e.get("namespace"), obj.get("name")
            if not ns or not pod:
                continue
            dep = (self.owner_of(ns, pod) if self.owner_of else None) or (e.get("labels") or {}).get(
                "deployment"
            )
            out.append(
                K8sEvent(
                    cluster=scope.cluster,
                    namespace=ns,
                    kind=obj.get("kind") or "Pod",
                    pod=pod,
                    deployment=dep,
                    reason=e["reason"],
                    type=e.get("type") or "Normal",
                    message=e.get("message") or "",
                    count=int(e.get("count") or 1),
                    first_seen=datetime.fromisoformat(e["firstTimestamp"].replace("Z", "+00:00")),
                    last_seen=datetime.fromisoformat(e["lastTimestamp"].replace("Z", "+00:00")),
                )
            )
        return out

    def events(self, scope: Scope, start: datetime, end: datetime, reasons: list[str]) -> list[K8sEvent]:
        evs = self._parse(scope, self._request(scope, start, end, reasons))
        if scope.app:
            evs = [e for e in evs if e.deployment == scope.app]
        return evs

    def has_cluster_events(self, cluster: str, now: datetime) -> bool:
        """Discovery probe: does Kfuse hold any Kubernetes event for this cluster in the last 24h?"""
        try:
            return bool(
                self._request(Scope(cluster=cluster), now - DISCOVERY_LOOKBACK, now, []).get("events")
            )
        except (httpx.HTTPError, ValueError) as e:
            log.info("Kfuse events probe failed (%s); using the fallback collector", e)
            return False


Choice = Literal["collector", "kfuse"]


def select_event_source(
    cfg: Config, rows: EventRows, now: datetime, kfuse: KfuseEventSource | None = None
) -> tuple[EventSource, str]:
    """Discovery: Kfuse if configured (or `auto`) and it holds this cluster's events, else the collector."""
    ev = cfg.events
    if ev.source != "collector" and (kfuse is not None or ev.kfuse_url):
        k = kfuse or KfuseEventSource(ev.kfuse_url, ev.kfuse_events_path, os.environ.get(ev.kfuse_token_env))
        if k.has_cluster_events(cfg.cluster, now):
            return k, f"Kfuse holds Kubernetes events for {cfg.cluster}"
        if ev.source == "kfuse":
            log.warning(
                "events.source=kfuse but Kfuse has no events for %s; falling back to collector", cfg.cluster
            )
    reason = (
        "events.source=collector" if ev.source == "collector" else "Kfuse not configured or has no events"
    )
    return CollectorEventSource(rows), reason
