"""Structured read-only Kubernetes views for agent tools, using the agent ServiceAccount.

`get_rollout_history` and `get_pod_status` return structured data (numbers the validator can check) rather
than kubectl text. The ApiClient is built from the agent kubeconfig, never from the service's own identity.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from kubernetes import client, config

SA_TOKEN = "/var/run/secrets/kubernetes.io/serviceaccount/token"


class AgentIdentityMissing(RuntimeError):
    """Neither an agent kubeconfig nor an in-cluster ServiceAccount: agent tools refuse to start."""


def agent_kubeconfig(configured: str | None) -> str | None:
    """Resolve the agent identity, failing closed.

    Returns the kubeconfig path, or None for the in-cluster ServiceAccount (the tool-server pod runs as the
    agent SA). Never falls back to a default kubeconfig, which is usually an admin identity.
    """
    if configured:
        if not Path(configured).is_file():
            raise AgentIdentityMissing(f"agent kubeconfig {configured} does not exist")
        return configured
    if os.environ.get("KUBERNETES_SERVICE_HOST") and Path(SA_TOKEN).is_file():
        return None
    raise AgentIdentityMissing(
        "no agent identity: set investigations.agent_kubeconfig or run in-cluster as the agent ServiceAccount"
    )


def agent_api_client(kubeconfig: str | None) -> client.ApiClient:
    """ApiClient for a resolved agent identity (see `agent_kubeconfig`): its kubeconfig, or the pod's SA."""
    if kubeconfig:
        api: client.ApiClient = config.new_client_from_config(config_file=kubeconfig)  # type: ignore[no-untyped-call]  # unannotated
        return api
    cfg = client.Configuration()
    config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]  # unannotated
    return client.ApiClient(cfg)


class KubeReader(Protocol):
    """Structured, read-only views the agent tools need (fakes in tests, AgentKubeReader live)."""

    def rollout_history(self, namespace: str, deployment: str) -> list[dict[str, Any]]: ...
    def pod_status(self, namespace: str, deployment: str) -> list[dict[str, Any]]: ...


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


class AgentKubeReader:
    """KubeReader backed by the Kubernetes API with the agent identity.

    Args:
        kubeconfig: agent kubeconfig path; None = in-cluster ServiceAccount of the tool-server pod.
    """

    def __init__(self, kubeconfig: str | None):
        api = agent_api_client(agent_kubeconfig(kubeconfig))
        self.apps = client.AppsV1Api(api)
        self.core = client.CoreV1Api(api)

    def _replicasets(self, namespace: str, deployment: str) -> list[Any]:
        dep = self.apps.read_namespaced_deployment(deployment, namespace)
        sel = ",".join(f"{k}={v}" for k, v in (dep.spec.selector.match_labels or {}).items())
        return [
            rs
            for rs in self.apps.list_namespaced_replica_set(namespace, label_selector=sel).items
            if rs.metadata is not None
            and any(
                o.kind == "Deployment" and o.name == deployment for o in rs.metadata.owner_references or []
            )
        ]

    def rollout_history(self, namespace: str, deployment: str) -> list[dict[str, Any]]:
        out = []
        for rs in self._replicasets(namespace, deployment):
            ann = rs.metadata.annotations or {}
            out.append(
                {
                    "replicaset": rs.metadata.name,
                    "revision": int(ann.get("deployment.kubernetes.io/revision", "0")),
                    "images": [c.image for c in rs.spec.template.spec.containers],
                    "created": _iso(rs.metadata.creation_timestamp),
                    "replicas": rs.status.replicas or 0,
                    "ready_replicas": rs.status.ready_replicas or 0,
                }
            )
        return sorted(out, key=lambda r: r["revision"])

    def pod_status(self, namespace: str, deployment: str) -> list[dict[str, Any]]:
        # Pod -> ReplicaSet -> Deployment via ownerReferences (never pod-name prefixes).
        rs_names = {rs.metadata.name for rs in self._replicasets(namespace, deployment)}
        pods = []
        for p in self.core.list_namespaced_pod(namespace).items:
            if p.metadata is None or p.spec is None:
                continue
            owners = {o.name for o in p.metadata.owner_references or [] if o.kind == "ReplicaSet"}
            if not owners & rs_names:
                continue
            containers = []
            for cs in (p.status.container_statuses if p.status else None) or []:
                term = cs.last_state.terminated if cs.last_state else None
                containers.append(
                    {
                        "name": cs.name,
                        "image": cs.image,
                        "ready": bool(cs.ready),
                        "restarts": cs.restart_count or 0,
                        "last_termination_reason": term.reason if term else None,
                        "last_termination_at": _iso(term.finished_at) if term else None,
                    }
                )
            pods.append(
                {
                    "pod": p.metadata.name,
                    "uid": p.metadata.uid,
                    "replicaset": next(iter(owners & rs_names)),
                    "phase": p.status.phase if p.status else None,
                    "node": p.spec.node_name,
                    "started": _iso(p.status.start_time) if p.status else None,
                    "containers": containers,
                }
            )
        return sorted(pods, key=lambda r: r["pod"])


class NodeInspector(Protocol):
    def inspect(self, node: str, command: str, args: dict[str, str]) -> dict[str, Any]: ...


class InspectorUnavailable(RuntimeError):
    """No inspector pod on that node, or it did not answer."""


class HttpNodeInspector:
    """Calls the inspector DaemonSet pod on a node (`GET /v1/<command>`).

    Args:
        urls: node -> base URL overrides (dev: port-forwards from the laptop).
        resolve: node -> inspector pod IP (production: listed with the agent identity).
    """

    def __init__(
        self, urls: dict[str, str], resolve: Callable[[str], str | None], port: int, timeout_s: float
    ):
        self.urls, self.resolve, self.port = urls, resolve, port
        self.client = httpx.Client(timeout=timeout_s, trust_env=False)

    def inspect(self, node: str, command: str, args: dict[str, str]) -> dict[str, Any]:
        base = self.urls.get(node)
        if base is None:
            ip = self.resolve(node)
            if ip is None:
                raise InspectorUnavailable(f"no node inspector pod on {node}")
            base = f"http://{ip}:{self.port}"
        try:
            r = self.client.get(f"{base.rstrip('/')}/v1/{command}", params=args)
        except httpx.HTTPError as e:
            raise InspectorUnavailable(f"inspector on {node} unreachable: {e}") from e
        body: dict[str, Any] = r.json()
        if r.status_code != 200:
            raise InspectorUnavailable(f"inspector on {node}: {body.get('error', r.status_code)}")
        return body


def inspector_resolver(reader: AgentKubeReader, namespace: str, label: str) -> Callable[[str], str | None]:
    """node name -> pod IP of the node-inspector DaemonSet pod on that node (None if there is none)."""

    def resolve(node: str) -> str | None:
        pods = reader.core.list_namespaced_pod(
            namespace, label_selector=label, field_selector=f"spec.nodeName={node}"
        ).items
        ips = [p.status.pod_ip for p in pods if p.status and p.status.pod_ip and p.status.phase == "Running"]
        return ips[0] if ips else None

    return resolve
