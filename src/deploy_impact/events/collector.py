"""Event collector: stores Kubernetes events before they expire (~1h) and container OOMKills.

Finding: the kubelet emits no `OOMKilled` Event for containers — the OOM shows up only in pod status
(`lastState.terminated.reason`). So this also watches Pods and records each OOMKilled termination as a
synthetic event (uid = pod uid / container / restartCount). Resumes from the last stored resourceVersion.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from kubernetes import client, watch
from kubernetes.client import CoreV1Event, V1Pod
from kubernetes.client.exceptions import ApiException

from deploy_impact.store.db import Store, utcnow

log = logging.getLogger(__name__)
KEEP_REASONS = {
    "OOMKilling",
    "OOMKilled",
    "Evicted",
    "BackOff",
    "FailedScheduling",
    "Killing",
    "Unhealthy",
    "FailedCreate",
    "Preempted",
    "NodeNotReady",
}
RETENTION = timedelta(days=30)


class OwnerResolver:
    """Pod → Deployment via ownerReferences (Pod → ReplicaSet → Deployment). Never name prefixes."""

    def __init__(self) -> None:
        self.core, self.apps = client.CoreV1Api(), client.AppsV1Api()
        self.rs_cache: dict[tuple[str, str], str | None] = {}

    def deployment_of_rs(self, ns: str, rs: str) -> str | None:
        k = (ns, rs)
        if k not in self.rs_cache:
            try:
                obj = self.apps.read_namespaced_replica_set(rs, ns)
                refs = obj.metadata.owner_references if obj.metadata else None
                self.rs_cache[k] = next((o.name for o in refs or [] if o.kind == "Deployment"), None)
            except ApiException:
                self.rs_cache[k] = None
        return self.rs_cache[k]

    def deployment_of_pod_obj(self, pod: V1Pod) -> str | None:
        meta = pod.metadata
        if meta is None or meta.namespace is None:
            return None
        for o in meta.owner_references or []:
            if o.kind == "ReplicaSet":
                return self.deployment_of_rs(meta.namespace, o.name)
        return None

    def deployment_of_pod(self, ns: str, name: str) -> str | None:
        try:
            return self.deployment_of_pod_obj(self.core.read_namespaced_pod(name, ns))
        except ApiException:
            return None


def _ts(*vals: datetime | None) -> datetime:
    for v in vals:
        if v:
            return v if v.tzinfo else v.replace(tzinfo=UTC)
    return utcnow()


class EventCollector:
    def __init__(self, store: Store, cluster: str, excluded: Callable[[str], bool] | None = None):
        """`excluded(namespace)` is asked on every event (normally `lambda ns: engine.cfg.namespace_excluded(ns)`),
        so a config hot-reload takes effect without restarting the watch."""
        self.store, self.cluster = store, cluster
        self.excluded = excluded or (lambda _ns: False)
        self.core = client.CoreV1Api()
        self.owners = OwnerResolver()

    # ----- events -----

    def _excluded(self, ns: str | None) -> bool:
        return ns is not None and self.excluded(ns)

    def handle_event(self, ev: CoreV1Event) -> None:
        if ev.reason not in KEEP_REASONS:
            return
        ns = ev.involved_object.namespace or ev.metadata.namespace
        if self._excluded(ns):
            return
        dep = None
        if ev.involved_object.kind == "Pod" and ns and ev.involved_object.name:
            dep = self.owners.deployment_of_pod(ns, ev.involved_object.name)
        first = _ts(ev.first_timestamp, ev.event_time, ev.metadata.creation_timestamp)
        last = _ts(ev.last_timestamp, ev.event_time, ev.first_timestamp, ev.metadata.creation_timestamp)
        self.store.upsert_event(
            cluster=self.cluster,
            uid=ev.metadata.uid,
            namespace=ns,
            kind=ev.involved_object.kind or "",
            name=ev.involved_object.name or "",
            deployment=dep,
            reason=ev.reason,
            type=ev.type or "Normal",
            message=(ev.message or "")[:2000],
            count=ev.count or 1,
            first_seen=first,
            last_seen=last,
        )

    # ----- pods (OOMKilled terminations) -----

    def handle_pod(self, pod: V1Pod) -> None:
        meta = pod.metadata
        if meta is None:
            return
        ns = meta.namespace
        if self._excluded(ns):
            return
        for cs in (pod.status.container_statuses or []) if pod.status else []:
            term = cs.last_state.terminated if cs.last_state else None
            if term is None or term.reason != "OOMKilled":
                continue
            uid = f"pod-oom/{meta.uid}/{cs.name}/{cs.restart_count}"
            t = _ts(term.finished_at, term.started_at)
            self.store.upsert_event(
                cluster=self.cluster,
                uid=uid,
                namespace=ns,
                kind="Pod",
                name=meta.name,
                deployment=self.owners.deployment_of_pod_obj(pod),
                reason="OOMKilled",
                type="Warning",
                message=f"container {cs.name} OOMKilled (exit {term.exit_code}), restart #{cs.restart_count}",
                count=1,
                first_seen=t,
                last_seen=t,
            )

    # ----- watch loops with resourceVersion resume -----

    def _watch(
        self,
        kind: str,
        list_fn: Callable[..., Any],
        handler: Callable[[Any], None],
        stop: Callable[[], bool],
    ) -> None:
        rv_key = f"collector:rv:{kind}"
        while not stop():
            rv = (self.store.kv_get(rv_key) or {}).get("rv")
            if rv is None:
                lst = list_fn()
                for item in lst.items:
                    handler(item)
                rv = lst.metadata.resource_version
                self.store.kv_set(rv_key, {"rv": rv})
            w = watch.Watch()  # type: ignore[no-untyped-call]  # kubernetes.watch is unannotated
            try:
                for e in w.stream(  # type: ignore[no-untyped-call]  # kubernetes.watch is unannotated
                    list_fn, resource_version=rv, timeout_seconds=300, allow_watch_bookmarks=True
                ):
                    obj = e["object"]
                    if e["type"] == "BOOKMARK":
                        rv = (
                            obj["metadata"]["resourceVersion"]
                            if isinstance(obj, dict)
                            else obj.metadata.resource_version
                        )
                    else:
                        handler(obj)
                        rv = obj.metadata.resource_version
                    self.store.kv_set(rv_key, {"rv": rv})
                    if stop():
                        break
            except ApiException as ex:
                if ex.status == 410:  # resourceVersion too old: relist (events are deduped by uid)
                    log.info("%s watch expired (410), relisting", kind)
                    self.store.kv_set(rv_key, {"rv": None})
                else:
                    log.warning("%s watch error: %s", kind, ex)
                    time.sleep(5)
            except Exception as ex:  # network blips: back off and resume from the stored rv
                log.warning("%s watch failed: %s", kind, ex)
                time.sleep(5)

    def run_events(self, stop: Callable[[], bool] = lambda: False) -> None:
        self._watch("events", self.core.list_event_for_all_namespaces, self.handle_event, stop)

    def run_pods(self, stop: Callable[[], bool] = lambda: False) -> None:
        self._watch("pods", self.core.list_pod_for_all_namespaces, self.handle_pod, stop)

    def prune(self) -> int:
        return self.store.prune_events(utcnow() - RETENTION)
