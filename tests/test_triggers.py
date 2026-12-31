"""Trigger funnel: severities, opt-in team alerts, memory forecast, resolved alerts on the
timeline, deduped flags attached to the open investigation, info flags to the digest, and the rollout hold."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from deploy_impact.artifacts.store import FilesystemArtifactStore
from deploy_impact.detector.dispatch import FlagDispatcher
from deploy_impact.detector.flags import Flag, flag_from_alert, resolution_from_alert
from deploy_impact.harness.investigate import attach_flag, enqueue, rollout_hold
from deploy_impact.intake.api import make_app
from deploy_impact.scheduler.engine import Engine
from deploy_impact.scope import Scope
from tests.conftest import T

from .test_scan_dispatch import SeasonalMetrics

CLUSTER = "kind-dev"
APP = Scope(cluster=CLUSTER, namespace="demo", app="podinfo")


def _alert(name, status="firing", **labels):
    return {"status": status, "labels": {"alertname": name, "namespace": "demo", "deployment": "podinfo", **labels},
            "startsAt": "2026-12-31T12:00:00Z", "fingerprint": "am-1"}  # fmt: skip


def _flag(severity="warning", trigger="scan_anomaly", family="memory"):
    return Flag(trigger=trigger, family=family, scope=APP, metric="memory_per_request", observed_at=T(0),
                summary="x", severity=severity)  # fmt: skip


def test_severity_comes_from_alert_labels():
    assert (
        flag_from_alert(_alert("DeployImpactOOMBurst", severity="critical"), CLUSTER).severity == "critical"
    )
    assert flag_from_alert(_alert("DeployImpactThrottling", severity="info"), CLUSTER).severity == "info"
    assert (
        flag_from_alert(_alert("DeployImpactThrottling", severity="page-me"), CLUSTER).severity == "warning"
    )


def test_memory_forecast_alert_maps_to_its_trigger_and_memory_family():
    f = flag_from_alert(_alert("DeployImpactMemoryForecast"), CLUSTER)
    assert f.trigger == "memory_forecast" and f.family == "memory"
    assert f.fingerprint == _flag().fingerprint  # dedupes with an OOM burst or a scan memory flag


def test_team_alerts_need_the_opt_in_label():
    assert flag_from_alert(_alert("HighLatencyCheckout"), CLUSTER) is None
    f = flag_from_alert(_alert("HighLatencyCheckout", agent="investigate", family="latency"), CLUSTER)
    assert f.trigger == "alert" and f.family == "latency" and f.scope == APP
    unknown = flag_from_alert(_alert("Weird", agent="investigate", family="bogus"), CLUSTER)
    assert unknown.family == "availability"
    no_ns = {"status": "firing", "labels": {"alertname": "NodeDown", "agent": "investigate"}}
    assert flag_from_alert(no_ns, CLUSTER) is None  # nothing to scope it to


def test_info_flags_go_to_the_digest_not_to_an_investigation(cfg, tmp_path):
    arts = FilesystemArtifactStore(tmp_path / "a")
    accepted = []
    d = FlagDispatcher(lambda: cfg, _Mem(), arts, on_accept=lambda f, ref: accepted.append(f))
    assert d.submit(_flag(severity="info"), T(0)) == "digest"
    assert accepted == [] and arts.list(Scope(cluster=CLUSTER), "investigations", "_digest/2026-12-31")


def test_deduped_flag_and_resolved_alert_join_the_investigation_timeline(cfg, store, cluster, tmp_path):
    cfg.cluster = CLUSTER
    disp = FlagDispatcher(lambda: cfg, store, FilesystemArtifactStore(tmp_path / "a"),
                          on_accept=lambda f, ref: enqueue(store, f, ref, T(0)),
                          on_dedupe=lambda f: attach_flag(store, f, T(1)))  # fmt: skip
    client = TestClient(make_app(Engine(cfg, store, SeasonalMetrics(), cluster), disp))
    fire = {"status": "firing", "alerts": [_alert("DeployImpactOOMBurst", severity="critical")]}
    assert client.post("/alerts", json=fire).json()["results"][0]["outcome"] == "accepted"
    assert disp.submit(_flag(), T(1)) == "deduped"
    done = {
        "status": "resolved",
        "alerts": [_alert("DeployImpactOOMBurst", status="resolved") | {"endsAt": "x"}],
    }
    r = client.post("/alerts", json=done).json()["results"][0]
    (job,) = store.list_jobs(type_="investigation")
    assert r["outcome"] == "resolved" and r["investigation"] == job.id
    events = [(e["event"], e.get("deduped", False)) for e in store.get(job.id).spec["timeline"]]
    assert events == [("flag", False), ("flag", True), ("resolved", False)]
    other = Scope(cluster="other-cluster", namespace="demo", app="podinfo")  # timelines are cluster-scoped
    assert store.append_investigation_timeline(other, job.spec["fingerprint"], {"event": "x"}) is None


def test_claim_takes_critical_before_older_warnings(store):
    warn = enqueue(store, _flag(family="cpu"), None, T(0))
    crit = enqueue(store, _flag(severity="critical"), None, T(1))
    assert store.claim_investigation("w", timedelta(minutes=5), T(2)).id == crit.id
    assert store.claim_investigation("w", timedelta(minutes=5), T(2)).id == warn.id


def test_non_deploy_flags_wait_for_the_first_checkpoint_of_an_active_rollout(store):
    store.insert_job(type="deploy_review", dedupe_key="dr-1", state="observing", cluster=CLUSTER, namespace="demo",
                     app="podinfo", deployment="podinfo", checkpoint_index=0, next_run_at=T(15),
                     spec={"checkpoints_s": [900, 3600]})  # fmt: skip
    assert rollout_hold(store, _flag(), T(0)) == T(15)
    assert rollout_hold(store, _flag(severity="critical"), T(0)) is None
    assert rollout_hold(store, _flag(trigger="deploy_regression"), T(0)) is None
    job = enqueue(store, _flag(), None, T(0))
    assert job.next_run_at == T(15) and job.spec["timeline"][-1]["event"] == "held_for_rollout"
    assert store.claim_investigation("w", timedelta(minutes=5), T(5)) is None
    assert store.claim_investigation("w", timedelta(minutes=5), T(15)).id == job.id


def test_resolution_ignores_alerts_we_would_not_investigate():
    assert (
        resolution_from_alert(_alert("Watchdog", status="resolved") | {"labels": {"alertname": "W"}}, CLUSTER)
        is None
    )
    assert resolution_from_alert(_alert("DeployImpactOOMBurst"), CLUSTER) is None  # still firing


class _Mem:
    def __init__(self):
        self.d = {}

    def kv_update(self, key, fn):
        new = fn(self.d.get(key))
        if new is not None:
            self.d[key] = new
        return new


def test_daily_digest_report_groups_info_flags_and_sums_investigation_cost(cfg, store, tmp_path):
    from deploy_impact.checks.periodic import PeriodicReporter
    from deploy_impact.publish.narrator import TemplateNarrator

    cfg.cluster = CLUSTER
    arts = FilesystemArtifactStore(tmp_path / "a")
    d = FlagDispatcher(lambda: cfg, _Mem(), arts)
    for minute in (0, 30, 90):
        d.submit(_flag(severity="info").model_copy(update={"observed_at": T(minute)}), T(minute))
    other = Flag(trigger="alert", family="cpu", scope=Scope(cluster=CLUSTER, namespace="kube-system", app="dns"),
                 metric="X", observed_at=T(5), summary="excluded namespace", severity="info")  # fmt: skip
    d.submit(other, T(5))
    job = enqueue(store, _flag(severity="critical"), None, T(10))
    store.save(job, state="published", created_at=T(10), results=[{"cost_usd": 0.0148}, {"cost_usd": 0.0216}])
    rep = PeriodicReporter(cfg, None, store, events=None, artifacts=arts).run(
        "daily-digest", ["*"], 86400, T(120), checks=["investigations_summary", "info_flags_digest"]
    )
    inv, dig = rep["sections"]
    assert inv["total_cost_usd"] == 0.0364 and inv["rows"][0]["runs"] == 2
    assert [(r["app"], r["count"]) for r in dig["rows"]] == [("demo/podinfo", 3)]  # kube-system excluded
    assert (
        dig["rows"][0]["first_seen"] == T(0).isoformat() and dig["rows"][0]["last_seen"] == T(90).isoformat()
    )
    text = TemplateNarrator().narrate(rep, None)
    assert "demo/podinfo" in text and "0.0364" in text
