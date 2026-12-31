"""Phase 7.4: last stable version, vs-last-stable comparison, batch reviews of deploy trains."""

from __future__ import annotations

from datetime import timedelta

from deploy_impact.scheduler import versions as V
from deploy_impact.scheduler.engine import Engine
from tests.conftest import FakeMetrics, T
from tests.test_analyzer import OLD, vals

TRAIN = [f"demo/podinfo:v4.{i}.0-{c * 7}" for i, c in enumerate("abcd")]


def _engine(cfg, store, cluster, head_vals):
    pods = {OLD: ["podinfo-old-a"]} | {img: [f"podinfo-t{i}-a"] for i, img in enumerate(TRAIN)}
    per = {OLD: vals()} | {img: vals() for img in TRAIN[:-1]} | {TRAIN[-1]: head_vals}
    return Engine(cfg, store, FakeMetrics(per, pods), cluster)


def _ship(e, cluster, image, old, at):
    cluster.set("demo/podinfo", image, old, at, at + timedelta(seconds=30))
    action, job = e.deploy_event("demo", "podinfo", source="argo_webhook", now=at)
    e.run_one("w", now=at + timedelta(seconds=40))  # rollout complete → observing
    return action, job


def test_four_versions_five_minutes_apart_make_one_batch_review(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    cluster.set("demo/podinfo", OLD, None, T(-600), T(-599))
    e = _engine(cfg, store, cluster, head_vals=vals(mem_mib=60))
    e.deploy_event("demo", "podinfo", source="poller", now=T(-500))  # OLD has run for hours: stable
    prev = OLD
    for i, img in enumerate(TRAIN):
        _ship(e, cluster, img, prev, T(5 * i))
        prev = img
    batches = [j for j in store.list_jobs(type_="batch_review")]
    assert len(batches) == 1
    b = batches[0]
    assert (b.old_image, b.new_image, b.batch_versions) == (OLD, TRAIN[-1], TRAIN)
    # the head's own deploy review is still observing; the batch runs after the head's first checkpoint
    head_done = T(15) + timedelta(seconds=30)
    for now in (T(16), head_done + timedelta(minutes=15, seconds=1)):
        while e.run_one("w", now=now) is not None:
            pass
    b = store.get(b.id)
    assert b.state == "completed" and b.verdict == "regression"
    a = b.results[0]["analysis"]
    assert a["kind"] == "batch_review" and a["target"]["old_image"] == OLD
    assert "Deploy train" in b.results[0]["text"] and "4 versions" in b.results[0]["text"]
    assert b.results[0]["artifacts"][0].endswith(f"/reviews/{b.id}/analysis-15m.json")


def test_single_early_supersede_is_not_a_train(cfg, store, cluster):
    cfg.dev.time_scale = 1.0
    cluster.set("demo/podinfo", OLD, None, T(-600), T(-599))
    e = _engine(cfg, store, cluster, head_vals=vals())
    e.deploy_event("demo", "podinfo", source="poller", now=T(-500))
    _ship(e, cluster, TRAIN[0], OLD, T(0))
    _ship(e, cluster, TRAIN[1], TRAIN[0], T(5))
    assert store.list_jobs(type_="batch_review") == []


def test_review_compares_with_last_stable_when_previous_version_was_short_lived(cfg, store, cluster):
    """v4.0 (short-lived) → v4.1: v4.1 is also compared with OLD, the last version that ran ≥ 1h."""
    cfg.dev.time_scale = 1.0
    cfg.deploy_review.batch_after_superseded = 5
    cluster.set("demo/podinfo", OLD, None, T(-600), T(-599))
    e = _engine(cfg, store, cluster, head_vals=vals())
    e.deploy_event("demo", "podinfo", source="poller", now=T(-500))
    _ship(e, cluster, TRAIN[0], OLD, T(0))
    _, job = _ship(e, cluster, TRAIN[1], TRAIN[0], T(5))
    j = e.run_one("w", now=T(5) + timedelta(seconds=30, minutes=15, milliseconds=1))
    assert j.id == job.id
    ls = j.results[0]["analysis"]["vs_last_stable"]
    assert ls["image"] == OLD and ls["verdict"] == "no_significant_change"


def _v(image, since, until, state="completed", verdict="no_significant_change", early=False):
    return V.Version(image, since, until, "j", state, verdict, early)


def test_last_stable_skips_short_regressed_and_rolled_back_versions():
    h = timedelta(hours=1)
    vs = [
        V.Version("v0", None, T(0), None, None, None, False),  # pre-existing: stable
        _v("v1", T(0), T(120)),  # ran 2h: stable
        _v("v2", T(120), T(130), state="superseded", early=True),  # 10 min
        _v("v3", T(130), T(300), verdict="regression"),
        _v("v4", T(300), T(400), state="rolled_back"),
        _v("v5", T(400), None),
    ]
    assert V.last_stable(vs, 5, h, T(500)).image == "v1"
    assert V.last_stable(vs, 1, h, T(500)).image == "v0"
    assert [v.image for v in V.trailing_train(vs[:3] + [vs[5]])] == ["v2"]


def test_regression_only_vs_last_stable_still_raises_a_flag(cfg, store, cluster):
    """Each step looked fine against its predecessor, but the sum vs last stable is a regression → flag."""
    from deploy_impact.detector.dispatch import FlagDispatcher

    cfg.dev.time_scale = 1.0
    cfg.deploy_review.batch_after_superseded = 5
    cluster.set("demo/podinfo", OLD, None, T(-600), T(-599))
    pods = {OLD: ["podinfo-old-a"], TRAIN[0]: ["podinfo-t0-a"], TRAIN[1]: ["podinfo-t1-a"]}
    per = {OLD: vals(mem_mib=25), TRAIN[0]: vals(mem_mib=26), TRAIN[1]: vals(mem_mib=26.5)}
    m = FakeMetrics(per, pods)
    e = Engine(cfg, store, m, cluster)
    got = []
    e.flags = FlagDispatcher(lambda: cfg, store, on_accept=lambda f, ref: got.append(f))
    e.deploy_event("demo", "podinfo", source="poller", now=T(-500))
    _ship(e, cluster, TRAIN[0], OLD, T(0))
    per[TRAIN[1]] = vals(mem_mib=38)  # +5.6% vs v4.0 (36): fine; +52% vs last stable OLD (25)
    per[TRAIN[0]] = vals(mem_mib=36)
    _ship(e, cluster, TRAIN[1], TRAIN[0], T(5))
    j = e.run_one("w", now=T(5) + timedelta(seconds=30, minutes=15, milliseconds=1))
    ls = j.results[0]["analysis"]["vs_last_stable"]
    assert ls["verdict"] == "regression"
    assert any(f.facts["compared_with"] == "last_stable" and f.family == "memory" for f in got)


def test_last_stable_that_ran_shorter_than_the_new_version_is_informational_only(cfg, store, cluster):
    """Decision 0028: a short-lived last stable version has younger pods; it must not turn a verdict."""
    cfg.dev.time_scale = 1.0
    cfg.deploy_review.batch_after_superseded = 5
    cfg.deploy_review.last_stable_min_runtime = "1m"
    cluster.set("demo/podinfo", OLD, None, T(-600), T(-599))
    pods = {OLD: ["podinfo-old-a"]} | {img: [f"podinfo-t{i}-a"] for i, img in enumerate(TRAIN[:3])}
    per = {OLD: vals(), TRAIN[0]: vals(mem_mib=20), TRAIN[1]: vals(mem_mib=29), TRAIN[2]: vals(mem_mib=30)}
    e = Engine(cfg, store, FakeMetrics(per, pods), cluster)
    e.deploy_event("demo", "podinfo", source="poller", now=T(-500))
    _ship(e, cluster, TRAIN[0], OLD, T(0))  # runs 5 min: "stable" with min runtime 1m
    _ship(e, cluster, TRAIN[1], TRAIN[0], T(5))  # superseded after 1 min
    _, job = _ship(e, cluster, TRAIN[2], TRAIN[1], T(6))
    j = e.run_one("w", now=T(6) + timedelta(seconds=30, minutes=15, milliseconds=1))
    assert j.id == job.id
    ls = j.results[0]["analysis"]["vs_last_stable"]
    assert ls["image"] == TRAIN[0] and ls["verdict"] == "regression" and ls["comparable"] is False
    assert j.results[0]["analysis"]["verdict"] == "no_significant_change"
    assert "Informational only" in j.results[0]["text"]
