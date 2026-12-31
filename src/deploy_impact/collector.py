"""Event collector: stores Kubernetes events before they expire (~1h) and container OOMKills.

Finding (Phase 4): the kubelet emits no `OOMKilled` Event for containers — the OOM shows up only in pod status
(`lastState.terminated.reason`). So this also watches Pods and records each OOMKilled termination as a
synthetic event (uid = pod uid / container / restartCount). Resumes from the last stored resourceVersion.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from kubernetes import client, watch
from kubernetes.client.exceptions import ApiException

from .store import Store, utcnow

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

    def __init__(self):
        self.core, self.apps = client.CoreV1Api(), client.AppsV1Api()
        self.rs_cache: dict[tuple[str, str], str | None] = {}

    def deployment_of_rs(self, ns: str, rs: str) -> str | None:
        k = (ns, rs)
        if k not in self.rs_cache:
            try:
                obj = self.apps.read_namespaced_replica_set(rs, ns)
                self.rs_cache[k] = next(
                    (o.name for o in obj.metadata.owner_references or [] if o.kind == "Deployment"), None
                )
            except ApiException:
                self.rs_cache[k] = None
        return self.rs_cache[k]

    def deployment_of_pod_obj(self, pod) -> str | None:
        for o in pod.metadata.owner_references or []:
            if o.kind == "ReplicaSet":
                return self.deployment_of_rs(pod.metadata.namespace, o.name)
        return None

    def deployment_of_pod(self, ns: str, name: str) -> str | None:
        try:
            return self.deployment_of_pod_obj(self.core.read_namespaced_pod(name, ns))
        except ApiException:
            return None


def _ts(*vals) -> datetime:
    for v in vals:
        if v:
            return v if v.tzinfo else v.replace(tzinfo=UTC)
    return utcnow()


class EventCollector:
    def __init__(self, store: Store, exclude_namespaces: list[str] | None = None):
        self.store = store
        self.exclude = set(exclude_namespaces or [])
        self.core = client.CoreV1Api()
        self.owners = OwnerResolver()

    # ----- events -----

    def handle_event(self, ev) -> None:
        if ev.reason not in KEEP_REASONS:
            return
        ns = ev.involved_object.namespace or ev.metadata.namespace
        if ns in self.exclude:
            return
        dep = None
        if ev.involved_object.kind == "Pod":
            dep = self.owners.deployment_of_pod(ns, ev.involved_object.name)
        first = _ts(ev.first_timestamp, ev.event_time, ev.metadata.creation_timestamp)
        last = _ts(ev.last_timestamp, ev.event_time, ev.first_timestamp, ev.metadata.creation_timestamp)
        self.store.upsert_event(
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

    def handle_pod(self, pod) -> None:
        ns = pod.metadata.namespace
        if ns in self.exclude:
            return
        for cs in (pod.status.container_statuses or []) if pod.status else []:
            term = cs.last_state.terminated if cs.last_state else None
            if term is None or term.reason != "OOMKilled":
                continue
            uid = f"pod-oom/{pod.metadata.uid}/{cs.name}/{cs.restart_count}"
            t = _ts(term.finished_at, term.started_at)
            self.store.upsert_event(
                uid=uid,
                namespace=ns,
                kind="Pod",
                name=pod.metadata.name,
                deployment=self.owners.deployment_of_pod_obj(pod),
                reason="OOMKilled",
                type="Warning",
                message=f"container {cs.name} OOMKilled (exit {term.exit_code}), restart #{cs.restart_count}",
                count=1,
                first_seen=t,
                last_seen=t,
            )

    # ----- watch loops with resourceVersion resume -----

    def _watch(self, kind: str, list_fn, handler, stop) -> None:
        rv_key = f"collector:rv:{kind}"
        while not stop():
            rv = (self.store.kv_get(rv_key) or {}).get("rv")
            if rv is None:
                lst = list_fn()
                for item in lst.items:
                    handler(item)
                rv = lst.metadata.resource_version
                self.store.kv_set(rv_key, {"rv": rv})
            w = watch.Watch()
            try:
                for e in w.stream(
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

    def run_events(self, stop=lambda: False) -> None:
        self._watch("events", self.core.list_event_for_all_namespaces, self.handle_event, stop)

    def run_pods(self, stop=lambda: False) -> None:
        self._watch("pods", self.core.list_pod_for_all_namespaces, self.handle_pod, stop)

    def prune(self) -> int:
        return self.store.prune_events(utcnow() - RETENTION)
