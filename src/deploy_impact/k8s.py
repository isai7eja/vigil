"""Read-only Kubernetes access: rollout state of Deployments (get/list/watch only; no secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

from kubernetes import client, config


def load_kube() -> None:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        config.load_kube_config(config_file=os.environ.get("KUBECONFIG"))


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


def _rs_revision(rs) -> int:
    return int((rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", "0"))


def _images(pod_spec) -> str:
    return ",".join(c.image for c in pod_spec.containers)


def rollout_info(namespace: str, deployment: str) -> RolloutInfo:
    apps = client.AppsV1Api()
    dep = apps.read_namespaced_deployment(deployment, namespace)
    sel = ",".join(f"{k}={v}" for k, v in (dep.spec.selector.match_labels or {}).items())
    rss = [
        rs
        for rs in apps.list_namespaced_replica_set(namespace, label_selector=sel).items
        if any(o.kind == "Deployment" and o.name == deployment for o in (rs.metadata.owner_references or []))
    ]
    rss.sort(key=_rs_revision, reverse=True)
    if not rss:
        raise LookupError(f"no ReplicaSets for {namespace}/{deployment}")
    new = rss[0]
    new_image = _images(new.spec.template.spec)
    old_image = next(
        (_images(rs.spec.template.spec) for rs in rss[1:] if _images(rs.spec.template.spec) != new_image),
        None,
    )
    st = dep.status
    desired = dep.spec.replicas if dep.spec.replicas is not None else 1
    complete = (
        (st.observed_generation or 0) >= dep.metadata.generation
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
    )
