"""Phase 7.10: environment + app profiles; recorded on kind, so the profiles must match that cluster."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from deploy_impact.cluster.annotations import AppDirectory
from deploy_impact.config import load_config
from deploy_impact.discovery.profiles import ProfileStore, refresh
from deploy_impact.metrics.source import FixtureSource
from deploy_impact.scope import Scope

ROOT = Path(__file__).resolve().parents[1]
F = ROOT / "tests" / "fixtures"


def _refresh(tmp_path, **kw):
    cfg = load_config(ROOT / "config" / "tasks.yaml")
    at = datetime.fromisoformat((F / "discovery_kind.at").read_text().strip().replace("Z", "+00:00"))
    store = ProfileStore(tmp_path / "profiles")
    apps = AppDirectory(lambda: {("demo", "podinfo"): {"deploy-impact/owners": "@demo-team"}})
    refs = refresh(
        cfg, FixtureSource(F / "discovery_kind.json"), store, apps, at, event_source="collector", **kw
    )
    return cfg, store, refs


def test_profiles_match_the_kind_cluster(tmp_path):
    cfg, store, refs = _refresh(tmp_path)
    assert refs == ["kind-deploy-impact/environment.json", "kind-deploy-impact/demo/podinfo/app.json"]
    env = store.read(refs[0])
    assert env["recording_rules_loaded"] and "deploy_impact:deployment_cpu:sum" in env["recorded_series"]
    # kind's local-path volumes expose no kubelet volume stats: storage forecasts cannot work there
    assert env["missing_metrics"] == [
        "kubelet_volume_stats_capacity_bytes",
        "kubelet_volume_stats_used_bytes",
    ]
    assert env["prometheus"]["scrape_interval_s_by_job"]["kubelet"] == 10.0
    assert {"kube-state-metrics", "ingress-nginx-controller-metrics", "demo/podinfo"} <= set(env["exporters"])
    assert env["events"]["source"] == "collector"
    app = store.read(refs[1])
    assert app["containers"] == [{"container": "podinfo", "image": "docker.io/demo/podinfo:v3.1.0-d806bf4"}]
    assert app["ingress"] == [{"host": "podinfo.local", "path": "/"}]
    assert "http_requests_total" in app["metrics_exposed"]
    assert not any(
        m.startswith("deploy_impact:") or m.startswith("container_") for m in app["metrics_exposed"]
    )
    assert app["traffic_profile"] == "podinfo" and app["owners"] == ["@demo-team"]
    assert app["typical_24h_median"]["pods"] == 2.0 and app["typical_24h_median"]["requests_per_s"] > 1
    assert (tmp_path / "profiles" / "kind-deploy-impact" / "demo" / "podinfo" / "notes.md").exists()


def test_only_new_apps_are_profiled_between_full_refreshes(tmp_path):
    _, store, _ = _refresh(tmp_path)
    _, _, refs = _refresh(tmp_path, only_new=True)
    assert refs == []
    assert store.has_app(Scope(cluster="kind-deploy-impact", namespace="demo", app="podinfo"))
