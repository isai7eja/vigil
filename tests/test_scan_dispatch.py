"""Continuous scan (seasonal baseline, streaks), flag dispatch (dedupe, cooldown, rate limit), /alerts intake."""

from __future__ import annotations

import json
from datetime import timedelta

from fastapi.testclient import TestClient

from deploy_impact.artifacts.store import FilesystemArtifactStore
from deploy_impact.cluster.annotations import AppDirectory
from deploy_impact.detector.dispatch import FlagDispatcher
from deploy_impact.detector.flags import Flag, flag_from_alert
from deploy_impact.detector.scan import Scanner, judge
from deploy_impact.intake.api import make_app
from deploy_impact.metrics.source import Sample
from deploy_impact.scheduler.engine import Engine
from deploy_impact.scope import Scope
from deploy_impact.service import scan_once
from tests.conftest import T

BASELINE_MEM = 50 * 2**20


class SeasonalMetrics:
    """Every scan series for demo/podinfo; memory jumps to `leak_bytes` at and after `leak_from`."""

    def __init__(self, leak_from=None, leak_bytes=4 * BASELINE_MEM, jitter=0.02):
        self.leak_from, self.leak_bytes, self.jitter = leak_from, leak_bytes, jitter
        self.calls: list[str] = []

    def query(self, promql, at):
        self.calls.append(promql)
        lab = {"namespace": "demo", "deployment": "podinfo"}
        wobble = 1 + self.jitter * ((int(at.timestamp()) // 60) % 3 - 1)  # deterministic ±2% noise
        if "deployment_memory:sum" in promql:
            mem = self.leak_bytes if self.leak_from and at >= self.leak_from else BASELINE_MEM * wobble
            return [Sample(lab, mem)]
        if "deployment_cpu_per_request" in promql:
            return [Sample(lab, 0.002 * wobble)]
        if "latency_p95" in promql:
            return [Sample(lab, 0.05 * wobble)]
        if "error_ratio" in promql or "throttling" in promql or "restarts_total" in promql:
            return [Sample(lab, 0.0)]
        if "kubelet_volume_stats" in promql:
            return []
        raise AssertionError(f"unexpected query {promql}")


class Mem:
    def __init__(self):
        self.d = {}

    def kv_get(self, k):
        return self.d.get(k)

    def kv_set(self, k, v):
        self.d[k] = v

    def kv_update(self, k, fn):
        new = fn(self.d.get(k))
        if new is not None:
            self.d[k] = new
        return new


def test_judge_needs_baseline_and_ignores_flat_tiny_changes():
    assert judge(10, [1, 1], 10, "pct", 4, 3)[0] == "insufficient_baseline"
    # flat baseline (MAD 0): +5% is below the 10% floor → normal; +50% → anomalous
    assert judge(1.05, [1, 1, 1], 10, "pct", 4, 3)[0] == "normal"
    assert judge(1.5, [1, 1, 1], 10, "pct", 4, 3)[0] == "anomalous"
    # decreases are never anomalous (every scan metric is "higher is worse")
    assert judge(0.1, [1, 1.1, 0.9], 10, "pct", 4, 3)[0] == "normal"
    # within the noise of a noisy baseline → normal even above the floor
    assert judge(1.3, [1, 1.4, 0.7, 1.2], 10, "pct", 4, 3)[0] == "normal"


def test_scan_flags_leak_once_after_three_consecutive_scans(cfg):
    cfg.dev.time_scale = 60  # baseline "day" = 24 minutes
    now = T(600)
    m = SeasonalMetrics(leak_from=now)
    kv = Mem()
    s = Scanner(cfg, m, kv, AppDirectory(lambda: {}))
    assert s.day_seconds() == 1440
    step = timedelta(minutes=5)
    results = [s.run(now + step * i) for i in range(5)]
    assert [len(r.flags) for r in results] == [0, 0, 1, 0, 0]
    f = results[2].flags[0]
    assert (f.trigger, f.family, f.metric, f.scope.app) == (
        "scan_anomaly",
        "memory",
        "memory_per_request",
        "podinfo",
    )
    assert f.facts["value"] > 3 * f.facts["baseline_median"]
    assert len(f.facts["baseline_values"]) == cfg.scan.anomaly.baseline_days
    mem = next(x for x in results[0].apps[0].metrics if x.metric == "memory_per_request")
    assert (mem.status, mem.streak) == ("anomalous", 1)
    cpu = next(x for x in results[0].apps[0].metrics if x.metric == "cpu_per_request")
    assert cpu.status == "normal"
    # baseline offsets are whole (scaled) days back, never "the last hour"
    assert any("deployment_memory:sum" in q for q in m.calls)


def test_scan_streak_resets_on_normal_scan(cfg):
    cfg.dev.time_scale = 60
    now = T(600)
    kv = Mem()
    leaky = Scanner(cfg, SeasonalMetrics(leak_from=now), kv, AppDirectory(lambda: {}))
    healthy = Scanner(cfg, SeasonalMetrics(), kv, AppDirectory(lambda: {}))
    step = timedelta(minutes=5)
    leaky.run(now)
    leaky.run(now + step)
    healthy.run(now + 2 * step)  # back to normal: streak resets
    assert leaky.run(now + 3 * step).flags == []
    assert leaky.run(now + 4 * step).flags == []
    assert len(leaky.run(now + 5 * step).flags) == 1


def test_scan_without_history_is_insufficient_baseline(cfg):
    class NoHistory(SeasonalMetrics):
        def query(self, promql, at):
            return super().query(promql, at) if at >= T(600) else []

    r = Scanner(cfg, NoHistory(), Mem(), AppDirectory(lambda: {})).run(T(600))
    assert {m.status for m in r.apps[0].metrics} == {"insufficient_baseline"}
    assert r.flags == []


def _flag(family="memory", trigger="scan_anomaly", app="podinfo"):
    return Flag(
        trigger=trigger,
        family=family,
        scope=Scope(cluster="kind-dev", namespace="demo", app=app),
        metric="memory_per_request",
        observed_at=T(0),
        summary="x",
    )


def test_dispatcher_dedupes_by_fingerprint_within_cooldown(cfg, tmp_path):
    arts = FilesystemArtifactStore(tmp_path / "a")
    d = FlagDispatcher(lambda: cfg, Mem(), arts)
    assert d.submit(_flag(), T(0)) == "accepted"
    assert d.submit(_flag(), T(30)) == "deduped"
    assert d.submit(_flag(family="cpu"), T(30)) == "accepted"  # other family → other fingerprint
    assert d.submit(_flag(), T(121)) == "accepted"  # cooldown 2h elapsed
    assert len(list((tmp_path / "a").rglob("flag.json"))) == 3


def test_alertmanager_oom_and_detector_memory_flag_share_fingerprint(cfg):
    alert = {
        "status": "firing",
        "labels": {"alertname": "DeployImpactOOMBurst", "namespace": "demo", "deployment": "podinfo"},
        "startsAt": "2026-12-31T10:00:00Z",
    }
    a = flag_from_alert(alert, "kind-dev")
    assert a is not None and a.trigger == "oom_burst" and a.source == "alertmanager"
    assert a.fingerprint == _flag().fingerprint
    assert flag_from_alert(alert | {"status": "resolved"}, "kind-dev") is None
    assert flag_from_alert({"status": "firing", "labels": {"alertname": "Watchdog"}}, "kind-dev") is None


def test_dispatcher_rate_limit_and_disabled_trigger(cfg):
    cfg.investigations.max_per_hour = 2
    d = FlagDispatcher(lambda: cfg, Mem())
    outcomes = [d.submit(_flag(app=f"a{i}"), T(0)) for i in range(3)]
    assert outcomes == ["accepted", "accepted", "rate_limited"]
    cfg.investigations.triggers = ["deploy_regression"]
    assert d.submit(_flag(app="other"), T(0)) == "not_enabled"


def test_alerts_endpoint_dedupes_with_detector(cfg, store, cluster, tmp_path):
    cfg.cluster = "kind-dev"
    eng = Engine(cfg, store, SeasonalMetrics(), cluster)
    disp = FlagDispatcher(lambda: cfg, store, FilesystemArtifactStore(tmp_path / "a"))
    client = TestClient(make_app(eng, disp))
    body = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "DeployImpactOOMBurst", "namespace": "demo", "deployment": "podinfo"},
            },
            {"status": "firing", "labels": {"alertname": "Watchdog"}},
        ],
    }
    r = client.post("/alerts", json=body).json()["results"]
    assert [x["outcome"] for x in r] == ["accepted", "ignored"]
    # the detector later flags a memory problem on the same app → same fingerprint → deduped
    from datetime import UTC, datetime

    assert disp.submit(_flag(), datetime.now(UTC)) == "deduped"
    assert TestClient(make_app(eng)).post("/alerts", json=body).status_code == 503


def test_scan_once_claims_slot_once_per_interval(cfg, store, cluster, tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACTS_ROOT", str(tmp_path / "a"))
    eng = Engine(cfg, store, SeasonalMetrics(), cluster)
    disp = FlagDispatcher(lambda: cfg, store, FilesystemArtifactStore(tmp_path / "a"))
    refs = scan_once(eng, disp, T(600))
    assert refs == ["kind-deploy-impact/demo/podinfo/scans/2026-12-31/22.json"]
    assert scan_once(eng, disp, T(601)) is None  # second replica, same slot
    assert scan_once(eng, disp, T(606)) == refs
    entries = json.loads(eng.artifacts.read_bytes(refs[0]))
    assert len(entries) == 2 and entries[0]["deployment"] == "podinfo"


def test_rate_limited_flag_is_not_left_claimed(cfg):
    cfg.investigations.max_per_hour = 1
    d = FlagDispatcher(lambda: cfg, Mem())
    assert d.submit(_flag(app="a"), T(0)) == "accepted"
    assert d.submit(_flag(app="b"), T(1)) == "rate_limited"
    assert d.submit(_flag(app="b"), T(61)) == "accepted"  # next hour: b was not blocked by a phantom cooldown


def test_dispatcher_claim_is_atomic_on_a_shared_store(cfg, store):
    """Two replicas = two dispatchers on one database: one fingerprint is accepted exactly once."""
    a, b = FlagDispatcher(lambda: cfg, store), FlagDispatcher(lambda: cfg, store)
    assert [a.submit(_flag(), T(0)), b.submit(_flag(), T(0)), a.submit(_flag(), T(1))] == [
        "accepted",
        "deduped",
        "deduped",
    ]
    assert store.kv_get(f"flag:{_flag().fingerprint}")["deduped"] == 2
