"""Offboarding: excluded namespaces (names or globs) are out everywhere; a deleted app's work ends and its
per-app state is pruned instead of lingering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from deploy_impact.events.collector import EventCollector
from deploy_impact.metrics.queries import ns_selector
from deploy_impact.service import housekeeping
from tests.conftest import T
from tests.test_analyzer import NEW, OLD
from tests.test_engine import KEY, make, rollout


def test_excluded_namespaces_accept_globs_everywhere(cfg, store, cluster):
    cfg.defaults.exclude_namespaces = ["kube-system", "team-*"]
    assert cfg.namespace_excluded("team-payments") and cfg.namespace_excluded("kube-system")
    assert not cfg.namespace_excluded("demo") and not cfg.namespace_excluded("kube-system-2")
    assert ns_selector(["*"], cfg.exclude_namespaces) == 'namespace!~"^(kube\\\\-system|team\\\\-.*)$"'
    e = make(cfg, store, cluster)
    cluster.set("team-payments/api", NEW, OLD, T(0), T(1))
    assert e.deploy_event("team-payments", "api", NEW, source="ci", now=T(1))[0] == "excluded"
    assert EventCollector(store, cfg.cluster, cfg.namespace_excluded)._excluded("team-x")


def test_a_review_of_a_deleted_deployment_gives_up(cfg, store, cluster):
    rollout(cluster, OLD, None, T(-60), T(-59))
    e = make(cfg, store, cluster)
    e.deploy_event("demo", "podinfo", source="poller", now=T(-10))
    _, job = e.deploy_event("demo", "podinfo", NEW, source="ci", now=T(0))
    del cluster.deps[KEY]  # the app was removed before its new image rolled out
    assert e.run_one("w1", now=T(1)).state == "waiting_for_rollout"  # may not exist yet: keep polling
    done = e.run_one("w1", now=T(0) + timedelta(hours=1, minutes=1))
    assert done.id == job.id and done.state == "insufficient_data" and "not found" in done.error


def test_per_app_state_of_gone_apps_is_pruned(cfg, store, cluster, tmp_path):
    from deploy_impact.artifacts.store import FilesystemArtifactStore, RetentionDays
    from deploy_impact.scheduler.engine import Engine
    from tests.conftest import FakeMetrics

    engine = Engine(cfg, store, FakeMetrics({}, {}), cluster, artifacts=FilesystemArtifactStore(tmp_path))
    keys = ("feedback:fp-gone", "seen:c/demo/gone", "scan:c/demo/gone/memory", "slack-thread:#c:1.0")
    for key in keys:
        store.kv_set(key, {"x": 1})
    r, now = RetentionDays(**cfg.artifacts.retention_days), datetime.now(UTC)
    housekeeping(engine, now + timedelta(days=1))
    assert [store.kv_get(k) is None for k in keys] == [
        False,
        False,
        True,
        False,
    ]  # only streaks go after a day
    housekeeping(engine, now + timedelta(days=r.reviews + 1))
    assert store.kv_get("seen:c/demo/gone") is None
    housekeeping(engine, now + timedelta(days=r.investigations + 1))
    assert store.kv_get("feedback:fp-gone") is None and store.kv_get("slack-thread:#c:1.0") is None


def test_only_not_found_means_deleted(monkeypatch):
    import pytest
    from kubernetes.client.exceptions import ApiException

    import deploy_impact.cluster.k8s as k8s
    from deploy_impact.scheduler.engine import K8sClusterView

    def fails(status):
        def rollout_info(ns, name):
            raise ApiException(status=status)

        return rollout_info

    monkeypatch.setattr(k8s, "rollout_info", fails(404))
    assert K8sClusterView().deployment("demo", "gone") is None
    monkeypatch.setattr(k8s, "rollout_info", fails(503))
    with pytest.raises(ApiException):  # an outage is retried, never taken for "deleted"
        K8sClusterView().deployment("demo", "podinfo")


def test_the_poller_refreshes_seen_so_only_gone_apps_expire(cfg, store, cluster, monkeypatch):
    rollout(cluster, OLD, None, T(-60), T(-59))
    e = make(cfg, store, cluster)
    e.deploy_event("demo", "podinfo", source="poller", now=T(-10))
    writes = []
    real = store.kv_set
    monkeypatch.setattr(store, "kv_set", lambda k, v: (writes.append(k), real(k, v)))
    assert e.deploy_event("demo", "podinfo", source="poller", now=T(0))[0] == "unchanged"
    assert writes == ["seen:" + cfg.cluster + "/demo/podinfo"]


def test_collector_follows_config_reloads(cfg, store):
    c = EventCollector(store, cfg.cluster, lambda ns: cfg.namespace_excluded(ns))
    assert not c._excluded("team-x")
    cfg.defaults.exclude_namespaces = ["team-*"]  # what a hot reload does
    assert c._excluded("team-x") and not c._excluded(None)


def test_alerts_for_excluded_namespaces_and_apps_start_no_investigation(cfg, store, monkeypatch):
    import deploy_impact.service as service
    from deploy_impact.cluster.annotations import AppDirectory
    from deploy_impact.detector.dispatch import FlagDispatcher
    from tests.test_scan_dispatch import _flag

    cfg.defaults.exclude_namespaces = ["team-*"]
    monkeypatch.setattr(
        service, "APPS", AppDirectory(lambda: {("demo", "podinfo"): {"deploy-impact/exclude": "true"}})
    )
    d = FlagDispatcher(lambda: cfg, store, None, app_allows=service._investigations_allowed)
    assert d.submit(_flag(), T(0)) == "not_enabled"  # demo/podinfo is annotated exclude
    flag = _flag()
    flag.scope = flag.scope.model_copy(update={"namespace": "team-payments"})
    assert d.submit(flag, T(0)) == "excluded"


def test_namespace_patterns_are_names_or_simple_globs():
    import pytest
    from pydantic import ValidationError

    from deploy_impact.config import DefaultsCfg

    assert ns_selector(["**", "demo"], []) == 'namespace!=""'  # "all", never a regex matching ""
    for bad in (["team-[ab]"], ["!demo"], ["Demo"], [""]):
        with pytest.raises(ValidationError):
            DefaultsCfg(exclude_namespaces=bad)
