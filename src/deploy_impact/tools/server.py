"""MCP tool server `deploy_impact` (plan 2.11): exposes one run's ToolBox over stdio.

The harness starts it once per investigation run (`deploy-impact tools serve --run RUN.json`); the run file
pins the job, run id and scope, so a server can never serve another run's scope.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from deploy_impact.scope import Scope
from deploy_impact.tools.toolbox import ToolBox, ToolContext, ToolError

log = logging.getLogger(__name__)
SERVER_NAME = "deploy_impact"
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
WRITES_OWN_ARTIFACTS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

TOOLS: list[tuple[str, ToolAnnotations, str]] = [
    ("get_environment_profile", READ_ONLY, "Cluster profile: metrics available, retention, scrape intervals, event source. Read first."),
    ("get_app_profile", READ_ONLY, "App profile: containers, images, metrics it exposes, ingress, owners, repo, 24h baselines."),
    ("get_app_notes", READ_ONLY, "Known issues and past findings for the app."),
    ("list_apps", READ_ONLY, "Apps known in this cluster (optionally one namespace)."),
    ("promql_query", READ_ONLY, "PromQL range query. Every selector needs namespace=\"<run namespace>\"; node metrics need cluster_wide=true. Times: ISO-8601 or now-1h. Returns per-series first/last/min/max/mean and an evidence_id."),
    ("get_rollout_history", READ_ONLY, "Version timeline (from deploy reviews) and ReplicaSet revisions with images."),
    ("get_pod_status", READ_ONLY, "Pods of the app: phase, node, restarts, last termination reason per container."),
    ("get_k8s_events", READ_ONLY, "Kubernetes events (OOMKilled, BackOff, FailedScheduling, ...) since a time."),
    ("kubectl", READ_ONLY, "Read-only kubectl (get, describe, logs, top, events, rollout history|status, auth can-i, explain). Pinned to the run namespace; no shell syntax; secrets redacted."),
    ("node_inspect", READ_ONLY, "Read-only node facts via the node inspector: meminfo, cpuinfo, loadavg, uptime, df, processes (top, by=rss|cpu), process (pid), cgroup (pod_uid), pressure, net_stats, kernel_log, kubelet_log (lines, grep), os_release. Only nodes running this app's pods."),
    ("list_playbooks", READ_ONLY, "Approved playbooks for this scope (app → cluster → global) with their inputs."),
    ("run_playbook", READ_ONLY, "Run an approved playbook in the sandbox with typed inputs; returns its JSON result as evidence."),
    ("run_adhoc_script", READ_ONLY, "Run a short Python script in the sandbox (60s, read-only SDK: from deploy_impact_sdk import prom, k8s, events, git, node, emit). Prefer playbooks."),
    ("propose_playbook", WRITES_OWN_ARTIFACTS, "Save a script as a proposed playbook for human review (never merged automatically)."),
    ("git_compare", READ_ONLY, "Commits and files changed between two SHAs of the app's repo."),
    ("git_read_file", READ_ONLY, "One file at a SHA (size-limited)."),
    ("kfuse_link", READ_ONLY, "Kfuse traces/logs URL for the app and a time window."),
    ("render_chart", WRITES_OWN_ARTIFACTS, "PNG chart from promql_query evidence ids, with optional version markers [{at, label}]."),
    ("save_note", WRITES_OWN_ARTIFACTS, "Append a short note to the app's notes (marked agent-written)."),
    ("submit_findings", WRITES_OWN_ARTIFACTS, "Finish the run with the findings contract. Every number must come from an evidence_id you cite."),
]  # fmt: skip


class RunSpec(BaseModel):
    """What one tool-server process serves (written by the harness before starting the agent)."""

    job_id: str
    run_id: str
    scope: Scope
    config_path: str
    database_url: str
    prometheus_url: str


def _wrap(fn: Callable[..., dict[str, Any]], name: str) -> Callable[..., dict[str, Any]]:
    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            raise McpToolError(str(e)) from e
        except Exception as e:  # an unexpected failure is reported to the agent and logged, never hidden
            log.exception("tool %s failed", name)
            raise McpToolError(f"{name} failed: {type(e).__name__}: {e}") from e

    return call


def build_server(box: ToolBox) -> MCPServer:
    server = MCPServer(
        name=SERVER_NAME,
        instructions=f"Read-only investigation tools for {box.ctx.scope}. Finish with submit_findings.",
    )
    for name, ann, desc in TOOLS:
        server.add_tool(_wrap(getattr(box, name), name), name=name, description=desc, annotations=ann)
    return server


def context_from_run(spec: RunSpec) -> ToolContext:
    """Production wiring of a ToolContext (Prometheus, Postgres, profiles, agent kube identity, git)."""
    from deploy_impact.artifacts.store import FilesystemArtifactStore
    from deploy_impact.config import load_config
    from deploy_impact.discovery.profiles import ProfileStore
    from deploy_impact.events.source import select_event_source
    from deploy_impact.metrics.source import PrometheusSource
    from deploy_impact.sandbox.runner import SandboxEnv, k8s_server_of
    from deploy_impact.store.db import Store
    from deploy_impact.tools.evidence import EvidenceRecorder
    from deploy_impact.tools.kube import (
        AgentKubeReader,
        HttpNodeInspector,
        agent_kubeconfig,
        inspector_resolver,
    )
    from deploy_impact.tools.kubectl import run_kubectl
    from deploy_impact.vcs.gitrefs import make_provider

    cfg = load_config(Path(spec.config_path))
    inv = cfg.investigations
    artifacts = FilesystemArtifactStore(cfg.artifacts.root)
    prom = PrometheusSource(spec.prometheus_url, cfg.metrics.timeout_s)
    store = Store(spec.database_url)
    # Fails closed before anything is built: no agent identity, no tool server.
    kubeconfig = agent_kubeconfig(inv.agent_kubeconfig or os.environ.get("DEPLOY_IMPACT_AGENT_KUBECONFIG"))
    kube = AgentKubeReader(kubeconfig)
    inspector = HttpNodeInspector(
        inv.node_inspector_urls,
        inspector_resolver(kube, inv.node_inspector_namespace, inv.node_inspector_label),
        inv.node_inspector_port,
        inv.tool_timeout_s,
    )
    return ToolContext(
        cfg=cfg,
        scope=spec.scope,
        recorder=EvidenceRecorder(artifacts, spec.scope, spec.job_id, spec.run_id),
        artifacts=artifacts,
        profiles=ProfileStore(cfg.artifacts.profiles_root),
        metrics=prom,
        events=select_event_source(cfg, store, datetime.now(UTC))[0],
        kube=kube,
        inspector=inspector,
        sandbox=SandboxEnv(
            namespace=spec.scope.namespace,
            prometheus_url=spec.prometheus_url,
            kubeconfig=kubeconfig,
            cluster_wide_prefixes=inv.cluster_wide_metric_prefixes,
            inspector_urls=inv.node_inspector_urls,
            github_repo=cfg.git.github_repo or None,
            github_api=cfg.git.github_api,
            k8s_server=k8s_server_of(kubeconfig),
        ),
        store=store,
        kubectl=lambda args: run_kubectl(args, kubeconfig, inv.tool_timeout_s, inv.tool_max_output_bytes),
        git=lambda repo: make_provider(cfg, repo),
        retention_s=prom.runtime_retention_seconds(),
    )


def serve(run_file: Path) -> None:
    spec = RunSpec.model_validate_json(run_file.read_text())
    build_server(ToolBox(context_from_run(spec))).run(transport="stdio")
