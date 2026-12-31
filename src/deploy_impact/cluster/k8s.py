"""Read-only Kubernetes access: rollout state of Deployments (get/list/watch only; no secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime

from kubernetes import client, config
from kubernetes.client import V1PodSpec, V1ReplicaSet


def load_kube() -> None:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()  # type: ignore[no-untyped-call]  # kubernetes.config is unannotated
    else:
        config.load_kube_config(  # type: ignore[no-untyped-call]  # kubernetes.config is unannotated
            config_file=os.environ.get("KUBECONFIG")
        )


@dataclass
class RolloutInfo:
    namespace: str
    deployment: str
    new_image: str
    old_image: str | None
    new_replicaset: str
    started_at: datetime  # creation of the new ReplicaSet
    completed_at: datetime | None  # NewReplicaSetAvailable and all replicas updated + available
    complete: bool
    revision: int
    annotations: dict[str, str] = field(default_factory=dict)  # the Deployment's (deploy-impact/* overrides)


def _rs_revision(rs: V1ReplicaSet) -> int:
    annotations = rs.metadata.annotations if rs.metadata else None
    return int((annotations or {}).get("deployment.kubernetes.io/revision", "0"))


def _owned_by(rs: V1ReplicaSet, deployment: str) -> bool:
    refs = rs.metadata.owner_references if rs.metadata else None
    return any(o.kind == "Deployment" and o.name == deployment for o in refs or [])


def _pod_spec(rs: V1ReplicaSet) -> V1PodSpec:
    if rs.spec.template is None or rs.spec.template.spec is None:
        raise LookupError(f"ReplicaSet {rs.metadata.name if rs.metadata else '?'} has no pod template")
    return rs.spec.template.spec


def _images(pod_spec: V1PodSpec) -> str:
    return ",".join(c.image or "" for c in pod_spec.containers)


def rollout_info(namespace: str, deployment: str) -> RolloutInfo:
    apps = client.AppsV1Api()
    dep = apps.read_namespaced_deployment(deployment, namespace)
    sel = ",".join(f"{k}={v}" for k, v in (dep.spec.selector.match_labels or {}).items())
    rss = [
        rs
        for rs in apps.list_namespaced_replica_set(namespace, label_selector=sel).items
        if _owned_by(rs, deployment)
    ]
    rss.sort(key=_rs_revision, reverse=True)
    if not rss:
        raise LookupError(f"no ReplicaSets for {namespace}/{deployment}")
    new = rss[0]
    if new.metadata is None or new.metadata.name is None or new.metadata.creation_timestamp is None:
        raise LookupError(f"newest ReplicaSet of {namespace}/{deployment} has no name/creationTimestamp")
    new_image = _images(_pod_spec(new))
    old_image = next(
        (_images(_pod_spec(rs)) for rs in rss[1:] if _images(_pod_spec(rs)) != new_image),
        None,
    )
    st = dep.status
    if st is None:
        raise LookupError(f"Deployment {namespace}/{deployment} has no status yet")
    generation = (dep.metadata.generation if dep.metadata else None) or 0
    desired = dep.spec.replicas if dep.spec.replicas is not None else 1
    complete = (
        (st.observed_generation or 0) >= generation
        and (st.updated_replicas or 0) == desired
        and (st.available_replicas or 0) >= desired
        and (st.replicas or 0) == desired
    )
    completed_at = None
    for c in st.conditions or []:
        if c.type == "Progressing" and c.reason == "NewReplicaSetAvailable":
            completed_at = c.last_update_time
    return RolloutInfo(
        namespace=namespace,
        deployment=deployment,
        new_image=new_image,
        old_image=old_image,
        new_replicaset=new.metadata.name,
        started_at=new.metadata.creation_timestamp,
        completed_at=completed_at if complete else None,
        complete=complete,
        revision=_rs_revision(new),
        annotations=dict((dep.metadata.annotations if dep.metadata else None) or {}),
    )
