"""Phase 7.6: Deployment annotations override config per app; invalid values are logged and ignored."""

from __future__ import annotations

from deploy_impact.cluster.annotations import parse_annotations
from deploy_impact.scheduler.engine import ClusterDeployment, Engine
from tests.conftest import FakeMetrics, T
from tests.test_analyzer import NEW, OLD


def test_valid_annotations_parse():
    ov = parse_annotations(
        {
            "deploy-impact/exclude": "false",
            "deploy-impact/slack-channel": "#payments-alerts",
            "deploy-impact/checkpoints": "15m,1h,6h",
            "deploy-impact/min-requests": "5000",
            "deploy-impact/owners": "@payments-oncall, @alice",
            "deploy-impact/repo": "github.com/org/checkout",
            "deploy-impact/investigations": "false",
            "kubectl.kubernetes.io/last-applied-configuration": "{}",
        }
    )
    assert ov.errors == []
    assert ov.checkpoints == ["15m", "1h", "6h"] and ov.min_requests == 5000
    assert ov.owners == ["@payments-oncall", "@alice"] and ov.repo == "org/checkout"
    assert ov.slack_channel == "#payments-alerts" and ov.investigations is False and ov.exclude is False


def test_invalid_annotations_are_ignored_individually():
    ov = parse_annotations(
        {
            "deploy-impact/checkpoints": "1h,15m",
            "deploy-impact/min-requests": "lots",
            "deploy-impact/slack-channel": "payments",
            "deploy-impact/exclude": "maybe",
            "deploy-impact/colour": "blue",
            "deploy-impact/owners": "@ok",
        }
    )
    assert len(ov.errors) == 5
    assert ov.checkpoints is None and ov.min_requests is None and ov.exclude is False
    assert ov.owners == ["@ok"]  # the valid one still applies
    assert any("unknown annotation" in e for e in ov.errors)


def _engine(cfg, store, cluster, annotations):
    cluster.deps["demo/podinfo"] = ClusterDeployment(NEW, OLD, T(0), T(1), True, annotations)
    return Engine(cfg, store, FakeMetrics({}, {}), cluster)


def test_annotations_flow_into_the_review_spec(cfg, store, cluster):
    e = _engine(
        cfg,
        store,
        cluster,
        {
            "deploy-impact/checkpoints": "5m,30m",
            "deploy-impact/min-requests": "10",
            "deploy-impact/owners": "@team",
        },
    )
    action, job = e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(2))
    assert action == "created"
    assert job.spec["checkpoints_s"] == [300, 1800] and job.spec["min_requests"] == 10
    assert job.spec["owners"] == ["@team"] and job.spec["investigations"] is True


def test_exclude_annotation_skips_the_app(cfg, store, cluster):
    e = _engine(cfg, store, cluster, {"deploy-impact/exclude": "true"})
    assert e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(2)) == ("excluded", None)


def test_scan_skips_excluded_apps_and_dispatcher_honours_investigations_off(cfg):
    from deploy_impact.cluster.annotations import AppDirectory
    from deploy_impact.detector.dispatch import FlagDispatcher
    from deploy_impact.detector.scan import Scanner
    from tests.test_scan_dispatch import Mem, SeasonalMetrics, _flag

    off = AppDirectory(lambda: {("demo", "podinfo"): {"deploy-impact/exclude": "true"}})
    assert Scanner(cfg, SeasonalMetrics(), Mem(), off).run(T(600)).apps == []
    quiet = AppDirectory(lambda: {("demo", "podinfo"): {"deploy-impact/investigations": "false"}})
    d = FlagDispatcher(
        lambda: cfg,
        Mem(),
        app_allows=lambda f: quiet.overrides_of(f.scope.namespace, f.scope.app).investigations,
    )
    assert d.submit(_flag(), T(0)) == "not_enabled"
    assert d.submit(_flag(app="other"), T(0)) == "accepted"
