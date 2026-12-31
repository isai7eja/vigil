"""Environment and app profiles (plan 2.8). Refreshed hourly and when a new app appears.

- `{root}/{cluster}/environment.json`: metrics present (Section 4 inputs), recorded rules, scrape interval
  per job, Prometheus retention, event source, Kfuse URL.
- `{root}/{cluster}/{namespace}/{app}/app.json`: containers and images, metrics the app exposes, ingress
  hosts, owners / Slack channel / repo (annotations), typical baselines (24h medians).
- `{root}/{cluster}/{namespace}/{app}/notes.md`: created empty; the agent appends via `save_note` (Phase 8).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from deploy_impact.cluster.annotations import AppOverrides
from deploy_impact.config import Config
from deploy_impact.metrics import queries as Q
from deploy_impact.metrics.source import MetricsSource
from deploy_impact.scope import Scope

log = logging.getLogger(__name__)
BASELINE_WINDOW_S = 24 * 3600
NOTES_HEADER = (
    "# Notes\n\nKnown issues and past findings. Agent-written entries are marked with job id and date.\n"
)


class Overrides(Protocol):
    def overrides_of(self, namespace: str, app: str) -> AppOverrides: ...


def _vals(m: MetricsSource, promql: str, at: datetime, *keys: str) -> list[tuple[tuple[str, ...], float]]:
    return [(tuple(s.labels.get(k, "") for k in keys), s.value) for s in m.query(promql, at)]


def environment_profile(
    cfg: Config, m: MetricsSource, now: datetime, event_source: str, retention_s: int | None
) -> dict[str, Any]:
    present = {name: bool(m.query(Q.disc_metric_present(name), now)) for name in Q.SECTION4_METRICS}
    intervals = {k[0]: round(v, 1) for k, v in _vals(m, Q.disc_scrape_interval_by_job(), now, "job") if k[0]}
    recorded = sorted(k[0] for k, _ in _vals(m, Q.disc_recorded_series(), now, "__name__"))
    return {
        "cluster": cfg.cluster,
        "generated_at": now.isoformat(),
        "prometheus": {
            "url": cfg.metrics.url,
            "retention_s": retention_s,
            "scrape_interval_s_by_job": intervals,
        },
        "section4_metrics_present": present,
        "missing_metrics": sorted(k for k, v in present.items() if not v),
        "recorded_series": recorded,
        "recording_rules_loaded": bool(recorded),
        "exporters": sorted(intervals),
        "events": {"source": event_source, "kfuse_url": cfg.events.kfuse_url or None},
        "metrics_series": cfg.metrics.series,
    }


def app_profile(
    cfg: Config, m: MetricsSource, ns: str, dep: str, now: datetime, ov: AppOverrides, argo_app: str | None
) -> dict[str, Any]:
    containers = [
        {"container": k[0], "image": k[1]}
        for k, _ in _vals(m, Q.disc_containers(ns, dep), now, "container", "image")
    ]
    exposed = sorted(k[0] for k, _ in _vals(m, Q.disc_app_metrics(ns, dep), now, "__name__"))
    service = dep  # Service name == Deployment name (decision 0012)
    hosts = [
        {"host": k[0], "path": k[1]}
        for k, _ in _vals(m, Q.disc_ingress_hosts(ns, service), now, "host", "path")
    ]
    base: dict[str, float | None] = {}
    for key, series, scale in (
        ("cpu_cores", "deploy_impact:deployment_cpu:sum", 1.0),
        ("memory_mib", "deploy_impact:deployment_memory:sum", 1 / 2**20),
        ("pods", "deploy_impact:deployment_pods:count", 1.0),
        ("requests_per_s", "deploy_impact:deployment_requests:rate5m", 1.0),
    ):
        got = m.query(Q.disc_baseline(series, ns, dep, BASELINE_WINDOW_S), now)
        base[key] = round(got[0].value * scale, 4) if got else None
    return {
        "scope": Scope(cluster=cfg.cluster, namespace=ns, app=dep).model_dump(),
        "generated_at": now.isoformat(),
        "deployment": dep,
        "argo_app": argo_app,
        "containers": containers,
        "metrics_exposed": exposed,
        "traffic_profile": cfg.traffic.assign.get(f"{ns}/{dep}", cfg.traffic.default),
        "ingress": hosts,
        "owners": ov.owners,
        "slack_channel": ov.slack_channel or cfg.defaults.slack_channel,
        "repo": ov.repo or (cfg.git.github_repo or None),
        "excluded": ov.exclude,
        "investigations": ov.investigations,
        "annotation_errors": ov.errors,
        "typical_24h_median": base,
    }


class ProfileStore:
    """Profiles on disk (same PVC as artifacts in kind). Writes are atomic."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _write(self, path: Path, obj: dict[str, Any]) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str))
        tmp.replace(path)
        return str(path.relative_to(self.root))

    def write_environment(self, cluster: str, profile: dict[str, Any]) -> str:
        return self._write(
            self.root.joinpath(*Scope(cluster=cluster).path_parts()[:1], "environment.json"), profile
        )

    def app_dir(self, scope: Scope) -> Path:
        return self.root.joinpath(*scope.path_parts())

    def has_app(self, scope: Scope) -> bool:
        return (self.app_dir(scope) / "app.json").exists()

    def write_app(self, scope: Scope, profile: dict[str, Any]) -> str:
        ref = self._write(self.app_dir(scope) / "app.json", profile)
        notes = self.app_dir(scope) / "notes.md"
        if not notes.exists():
            notes.write_text(NOTES_HEADER)
        return ref

    def read(self, ref: str) -> dict[str, Any]:
        out: dict[str, Any] = json.loads((self.root / ref).read_text())
        return out


def refresh(
    cfg: Config,
    m: MetricsSource,
    store: ProfileStore,
    overrides: Overrides,
    now: datetime,
    *,
    event_source: str,
    retention_s: int | None = None,
    argo_apps: dict[tuple[str, str], str] | None = None,
    only_new: bool = False,
) -> list[str]:
    """Write the environment profile and one app profile per Deployment in scope. Returns refs written."""
    refs = (
        []
        if only_new
        else [
            store.write_environment(cfg.cluster, environment_profile(cfg, m, now, event_source, retention_s))
        ]
    )
    sel = Q.ns_selector(["*"], cfg.exclude_namespaces)
    for (ns, dep), _ in _vals(m, Q.disc_deployments(sel), now, "namespace", "deployment"):
        if not ns or not dep:
            continue
        scope = Scope(cluster=cfg.cluster, namespace=ns, app=dep)
        if only_new and store.has_app(scope):
            continue
        prof = app_profile(
            cfg, m, ns, dep, now, overrides.overrides_of(ns, dep), (argo_apps or {}).get((ns, dep))
        )
        refs.append(store.write_app(scope, prof))
        log.info("profile written for %s/%s", ns, dep)
    return refs
