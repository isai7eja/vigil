"""Sandbox SDK for playbooks and ad-hoc scripts (plan 2.11): read-only access, scoped to the run.

    from deploy_impact_sdk import prom, k8s, events, git, node, emit, inputs

- `prom.query(q)`, `prom.query_range(q, start, end, step)`: same namespace rule as the `promql_query` tool.
- `k8s.get(kind, name)`, `k8s.list(kind)`: get/list only, pinned to the run namespace (nodes are cluster-wide).
- `events.list(since_s)`: Kubernetes events of the namespace (the API keeps about 1h).
- `git.compare(old, new)`: commits/files between two SHAs of the app repo.
- `node.inspect(node, command, **args)`: the node inspector's fixed commands.
- `emit(result)`: the script's JSON result (becomes evidence); `inputs`: the playbook inputs.

Configuration comes from the `DEPLOY_IMPACT_SDK` environment variable, written by the sandbox runner.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from deploy_impact.tools.promql_guard import check_scope

_CFG: dict[str, Any] = json.loads(os.environ.get("DEPLOY_IMPACT_SDK", "{}"))
inputs: dict[str, Any] = _CFG.get("inputs", {})
namespace: str | None = _CFG.get("namespace")
_http = httpx.Client(timeout=float(_CFG.get("timeout_s", 20)), trust_env=False)
READ_KINDS = {
    "pods": ("CoreV1Api", "list_namespaced_pod", "read_namespaced_pod"),
    "events": ("CoreV1Api", "list_namespaced_event", "read_namespaced_event"),
    "services": ("CoreV1Api", "list_namespaced_service", "read_namespaced_service"),
    "configmaps": ("CoreV1Api", "list_namespaced_config_map", "read_namespaced_config_map"),
    "persistentvolumeclaims": ("CoreV1Api", "list_namespaced_persistent_volume_claim", "read_namespaced_persistent_volume_claim"),
    "deployments": ("AppsV1Api", "list_namespaced_deployment", "read_namespaced_deployment"),
    "replicasets": ("AppsV1Api", "list_namespaced_replica_set", "read_namespaced_replica_set"),
    "nodes": ("CoreV1Api", "list_node", "read_node"),
}  # fmt: skip


class SdkError(RuntimeError):
    """A refused or failed SDK call."""


class _Prom:
    def _check(self, q: str, cluster_wide: bool) -> None:
        check_scope(q, _CFG.get("namespace"), cluster_wide, _CFG.get("cluster_wide_prefixes", []))

    def query(self, q: str, cluster_wide: bool = False) -> list[dict[str, Any]]:
        self._check(q, cluster_wide)
        r = _http.post(f"{_CFG['prometheus_url']}/api/v1/query", data={"query": q})
        body = r.json()
        if body.get("status") != "success":
            raise SdkError(f"prometheus: {body.get('error')}")
        return [{"labels": x["metric"], "value": float(x["value"][1])} for x in body["data"]["result"]]

    def query_range(
        self,
        q: str,
        start_s_ago: int = 3600,
        end_s_ago: int = 0,
        step_s: int = 60,
        cluster_wide: bool = False,
    ) -> list[dict[str, Any]]:
        self._check(q, cluster_wide)
        now = datetime.now(UTC)
        r = _http.post(
            f"{_CFG['prometheus_url']}/api/v1/query_range",
            data={"query": q, "start": (now - timedelta(seconds=start_s_ago)).timestamp(),
                  "end": (now - timedelta(seconds=end_s_ago)).timestamp(), "step": step_s},
        )  # fmt: skip
        body = r.json()
        if body.get("status") != "success":
            raise SdkError(f"prometheus: {body.get('error')}")
        return [{"labels": x["metric"], "points": [(float(t), float(v)) for t, v in x["values"]]}
                for x in body["data"]["result"]]  # fmt: skip


_k8s_client: Any = None


def preload() -> None:
    """Build the Kubernetes client now (the sandbox guard makes the kubeconfig unreadable afterwards).

    No-op without an agent kubeconfig or in-cluster service env; `k8s.*` then fails with SdkError.
    """
    global _k8s_client
    if not (_CFG.get("kubeconfig") or os.environ.get("KUBERNETES_SERVICE_HOST")):
        return
    from kubernetes import client, config

    if _CFG.get("kubeconfig"):
        _k8s_client = config.new_client_from_config(config_file=_CFG["kubeconfig"])  # type: ignore[no-untyped-call]
    else:
        cfg = client.Configuration()
        config.load_incluster_config(client_configuration=cfg)  # type: ignore[no-untyped-call]
        _k8s_client = client.ApiClient(cfg)


class _K8s:
    def _api(self, cls: str) -> Any:
        from kubernetes import client

        if _k8s_client is None:
            raise SdkError(
                "no agent Kubernetes identity configured for this run (read-only kubeconfig required)"
            )
        return getattr(client, cls)(_k8s_client)

    def _call(self, kind: str, verb: int, name: str | None = None) -> Any:
        if kind not in READ_KINDS:
            raise SdkError(f"kind {kind} not readable; allowed: {sorted(READ_KINDS)}")
        cls, list_fn, read_fn = READ_KINDS[kind]
        api = self._api(cls)
        ns = _CFG["namespace"]
        if kind == "nodes":
            out = getattr(api, read_fn)(name) if verb else getattr(api, list_fn)()
        else:
            out = getattr(api, read_fn)(name, ns) if verb else getattr(api, list_fn)(ns)
        return api.api_client.sanitize_for_serialization(out)

    def list(self, kind: str) -> Any:
        return self._call(kind, 0)

    def get(self, kind: str, name: str) -> Any:
        return self._call(kind, 1, name)


class _Events:
    def list(self, since_s: int = 3600) -> list[dict[str, Any]]:
        cut = datetime.now(UTC) - timedelta(seconds=since_s)
        items = _K8s().list("events").get("items", [])
        out = []
        for e in items:
            last = (
                e.get("lastTimestamp")
                or e.get("eventTime")
                or (e.get("metadata") or {}).get("creationTimestamp")
            )
            if last and datetime.fromisoformat(str(last).replace("Z", "+00:00")) >= cut:
                out.append({"reason": e.get("reason"), "type": e.get("type"), "message": e.get("message"),
                            "object": (e.get("involvedObject") or {}).get("name"), "count": e.get("count"),
                            "last_seen": last})  # fmt: skip
        return out


class _Git:
    def compare(self, old_sha: str, new_sha: str) -> dict[str, Any]:
        from deploy_impact.vcs.gitrefs import GitHubProvider, check_ref

        check_ref(old_sha)
        check_ref(new_sha)
        if not _CFG.get("github_repo"):
            raise SdkError("no repository configured for this app")
        return GitHubProvider(
            _CFG["github_repo"], api=_CFG.get("github_api", "https://api.github.com")
        ).compare(old_sha, new_sha)


class _Node:
    def inspect(self, node_name: str, command: str, **args: Any) -> dict[str, Any]:
        base = (_CFG.get("inspector_urls") or {}).get(node_name)
        if not base:
            raise SdkError(f"no node inspector reachable for {node_name}")
        r = _http.get(f"{base}/v1/{command}", params={k: str(v) for k, v in args.items()})
        body: dict[str, Any] = r.json()
        if r.status_code != 200:
            raise SdkError(str(body.get("error")))
        return body


prom, k8s, events, git, node = _Prom(), _K8s(), _Events(), _Git(), _Node()


def emit(result: Any) -> None:
    """Record the script's result (JSON-serialisable). Called once; the last call wins."""
    Path(_CFG["result_path"]).write_text(json.dumps(result, default=str))
