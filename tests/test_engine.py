import threading
from datetime import timedelta

from deploy_impact.scheduler.engine import Engine
from deploy_impact.store.db import LEASE, Store
from tests.conftest import FakeMetrics, T
from tests.test_analyzer import NEW, OLD, vals

KEY = "demo/podinfo"
V3 = "demo/podinfo:v3.0.0-ccccccc"


def make(cfg, store, cluster, new_vals=None):
    pods = {OLD: ["podinfo-old-a"], NEW: ["podinfo-new-a"], V3: ["podinfo-v3-a"]}
    m = FakeMetrics({OLD: vals(), NEW: new_vals or vals(), V3: vals()}, pods)
    return Engine(cfg, store, m, cluster)


def rollout(cluster, image, old, t_start, t_done, complete=True):
    cluster.set(KEY, image, old, t_start, t_done if complete else None, complete)


def test_one_commit_one_job_whichever_path_first(cfg, store, cluster):
    rollout(cluster, OLD, None, T(-60), T(-59))
    e = make(cfg, store, cluster)
    assert e.deploy_event("demo", "podinfo", source="poller", now=T(-10))[0] == "baseline_recorded"
    # CI fires first (before Argo applied), then webhook, then poller
    a1, j1 = e.deploy_event("demo", "podinfo", NEW, source="ci", now=T(0))
    rollout(cluster, NEW, OLD, T(0.5), T(1))
    a2, j2 = e.deploy_event("demo", "podinfo", source="argo_webhook", gitops_revision="abc", now=T(1))
    a3, j3 = e.deploy_event("demo", "podinfo", source="poller", now=T(2))
    assert (a1, a2, a3) == ("created", "duplicate", "unchanged")
    assert j1.id == j2.id
    jobs = store.list_jobs()
    assert len(jobs) == 1 and jobs[0].old_image == OLD and jobs[0].gitops_revision == "abc"


def test_full_lifecycle_with_checkpoints(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    rollout(cluster, OLD, None, T(-60), T(-59))
    e = make(cfg, store, cluster, new_vals=vals(mem_mib=60))
    e.deploy_event("demo", "podinfo", source="poller", now=T(-10))
    rollout(cluster, NEW, OLD, T(0), T(1), complete=False)
    _, job = e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(0))
    j = e.run_one("w1", now=T(0.2))
    assert j.state == "waiting_for_rollout"
    rollout(cluster, NEW, OLD, T(0), T(1))
    j = e.run_one("w1", now=T(1.5))
    assert j.state == "observing" and j.rollout_completed_at == T(1)
    assert j.next_run_at == T(16)  # 15m checkpoint
    assert e.run_one("w1", now=T(10)) is None  # not due yet
    for now in (T(16), T(61)):
        j = e.run_one("w1", now=now)
    assert j.state == "completed" and j.verdict == "regression"
    assert [r["checkpoint"] for r in j.results] == ["15m", "1h"]
    assert j.results[-1]["analysis"]["right_sizing"]
    assert j.results[1]["published"] != {}  # 1h regression published to file


def test_dev_time_scale_floor(cfg, store, cluster):
    cfg.dev.time_scale = 60
    rollout(cluster, NEW, OLD, T(0), T(1))
    e = make(cfg, store, cluster)
    _, job = e.deploy_event("demo", "podinfo", NEW, old_image=OLD, source="ci", now=T(0))
    j = e.run_one("w", now=T(1.1))
    assert j.next_run_at == T(4)  # 15m/60 = 15s, floored to 3m


def test_supersede_keeps_partial_results(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    rollout(cluster, NEW, OLD, T(0), T(1))
    e = make(cfg, store, cluster)
    _, j2 = e.deploy_event("demo", "podinfo", NEW, old_image=OLD, source="ci", now=T(0))
    e.run_one("w", now=T(1.1))
    e.run_one("w", now=T(16))
    rollout(cluster, V3, NEW, T(30), T(31))
    action, j3 = e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(30))
    assert action == "created" and j3.old_image == NEW
    j2 = store.get(j2.id)
    assert j2.state == "superseded" and len(j2.results) == 1


def test_rollback(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    rollout(cluster, NEW, OLD, T(0), T(1))
    e = make(cfg, store, cluster, new_vals=vals(mem_mib=60))
    _, j = e.deploy_event("demo", "podinfo", NEW, old_image=OLD, source="ci", now=T(0))
    e.run_one("w", now=T(1.1))
    e.run_one("w", now=T(16))
    rollout(cluster, OLD, NEW, T(20), T(21))
    action, rb = e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(20))
    assert action == "created_after_rollback"
    j = store.get(j.id)
    assert j.state == "rolled_back" and j.results[0]["analysis"]["verdict"] == "regression"
    # the rollback itself is reviewed (NEW → OLD), and a second notification does not duplicate it
    assert (rb.old_image, rb.new_image) == (NEW, OLD)
    assert e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(21))[0] == "duplicate"
    assert len(store.list_jobs()) == 2


def test_worker_detects_rollback_itself(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    rollout(cluster, NEW, OLD, T(0), T(1))
    e = make(cfg, store, cluster)
    _, j = e.deploy_event("demo", "podinfo", NEW, old_image=OLD, source="ci", now=T(0))
    e.run_one("w", now=T(1.1))
    rollout(cluster, OLD, NEW, T(5), T(6))  # webhook dropped
    j = e.run_one("w", now=T(16))
    assert j.state == "rolled_back"


def test_crashed_worker_job_is_resumed_not_lost(cfg, store, cluster):
    rollout(cluster, NEW, OLD, T(0), T(1))
    e = make(cfg, store, cluster)
    _, j = e.deploy_event("demo", "podinfo", NEW, old_image=OLD, source="ci", now=T(0))
    claimed = store.claim_due("dead-worker", now=T(1.1))  # worker dies right after claiming
    assert claimed.id == j.id
    assert e.run_one("w2", now=T(1.2)) is None  # lease still held
    j = e.run_one("w2", now=T(1.1) + LEASE + timedelta(seconds=1))
    assert j.state == "observing"


def test_two_workers_never_run_same_job(cfg, tmp_path, cluster):
    store = Store(f"sqlite:///{tmp_path / 'c.db'}", create=True)
    for i in range(20):
        store.insert_job(
            type="periodic_report", dedupe_key=f"k{i}", state="scheduled", next_run_at=T(0), spec={}
        )
    got: list[str] = []
    lock = threading.Lock()

    def worker(name):
        while True:
            j = store.claim_due(name, now=T(1))
            if j is None:
                return
            with lock:
                got.append(j.id)

    ts = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(got) == 20 and len(set(got)) == 20


def test_cron_materialization_is_restart_safe(cfg, store, cluster):
    e = make(cfg, store, cluster)
    # 2026-12-31 is a Thursday. First tick only records the baseline.
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 31, 8, 0, tzinfo=UTC)
    assert e.materialize_reports(now=t0) == []
    created = e.materialize_reports(now=t0 + timedelta(hours=1, seconds=5))
    assert sorted(j.report_name for j in created) == ["daily-digest", "daily-health"]
    assert (
        e.materialize_reports(now=t0 + timedelta(hours=1, seconds=35)) == []
    )  # restart / next tick: no duplicate
    # downtime over several fire times → only the most recent missed run
    created = e.materialize_reports(now=t0 + timedelta(days=5))
    names = sorted(j.report_name for j in created)
    assert names == ["daily-digest", "daily-health", "weekly-right-sizing"]


def test_report_retries_then_fails(cfg, store, cluster):
    e = make(cfg, store, cluster)
    j = e.enqueue_report_now("daily-health", now=T(0))

    def boom(*a, **k):
        raise RuntimeError("prometheus down")

    e.metrics.query = boom
    now = T(0)
    for _ in range(4):
        j = e.run_one("w", now=now)
        now = j.next_run_at or now
    assert j.state == "failed" and j.attempts == 4


def test_excluded_namespace(cfg, store, cluster):
    e = make(cfg, store, cluster)
    assert e.deploy_event("deploy-impact", "api", "x:1", source="ci")[0] == "excluded"


def test_review_outputs_go_to_artifact_store_and_regression_flags_dispatch(cfg, store, cluster):
    from deploy_impact.detector.dispatch import FlagDispatcher

    cfg.dev.time_scale = 1.0
    rollout(cluster, OLD, None, T(-60), T(-59))
    e = make(cfg, store, cluster, new_vals=vals(mem_mib=60))
    submitted = []
    e.flags = FlagDispatcher(lambda: cfg, store, e.artifacts, on_accept=lambda f, ref: submitted.append(f))
    e.deploy_event("demo", "podinfo", source="poller", now=T(-10))
    rollout(cluster, NEW, OLD, T(0), T(1))
    e.deploy_event("demo", "podinfo", source="argo_webhook", now=T(0))
    for now in (T(1.5), T(16), T(61)):
        j = e.run_one("w1", now=now)
    assert j.verdict == "regression"
    refs = j.results[-1]["artifacts"]
    assert refs == [
        f"{cfg.cluster}/demo/podinfo/reviews/{j.id}/analysis-1h.json",
        f"{cfg.cluster}/demo/podinfo/reviews/{j.id}/verdict-1h.md",
    ]
    assert e.artifacts.read_bytes(refs[1]).decode() == j.results[-1]["text"]
    # one flag per family; the second published checkpoint dedupes into the first
    assert [(f.trigger, f.family, f.parent_job_id) for f in submitted] == [
        ("deploy_regression", "memory", j.id)
    ]
