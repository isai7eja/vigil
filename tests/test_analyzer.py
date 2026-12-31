from deploy_impact.detector.review import Analyzer, DeployTarget
from tests.conftest import FakeMetrics, T

OLD, NEW = "demo/podinfo:v1.0.0-aaaaaaa", "demo/podinfo:v2.0.0-bbbbbbb"


def vals(rps=8.0, cpu=0.004, mem_mib=25.0, lat_s=0.0048, err_rps=0.04, thr=0.0, restarts=0.0, oom=None):
    # order matters: most specific substrings first
    return {
        'status=~"5.."': err_rps,
        "count_over_time": 10.0,
        "http_requests_total": rps,
        "http_request_duration_seconds_bucket": lat_s,
        "cfs_throttled": thr,
        "container_cpu_usage_seconds_total": cpu,
        "container_cpu:rate5m": cpu,  # recorded series (default)
        "container_memory_working_set_bytes": mem_mib * 2**20,
        "container_memory_working_set:bytes": mem_mib * 2**20,
        "restarts_total": restarts,
        "OOMKilled": oom,
        "resource_requests": 0.05,
        "resource_limits": 0.5,
        "spec_replicas": 2.0,
    }


def target():
    return DeployTarget("demo", "podinfo", OLD, NEW, T(0), T(1))


def run(cfg, old_vals, new_vals, lw_vals=None, checkpoint_s=3600, now=T(61), **kw):
    pods = {OLD: ["podinfo-old-a", "podinfo-old-b"], NEW: ["podinfo-new-a", "podinfo-new-b"]}
    per = {OLD: old_vals, NEW: new_vals}
    if lw_vals:
        pods["*"] = ["podinfo-lw-a"]
        per["*"] = lw_vals
    m = FakeMetrics(per, pods)
    return Analyzer(cfg, m).analyze_deploy(target(), checkpoint_s, now, **kw), m


def status(a, name):
    return next(c for c in a.checks if c.name == name).status


def test_memory_regression(cfg):
    a, _ = run(cfg, vals(), vals(mem_mib=60))
    assert a.verdict == "regression"
    assert status(a, "memory_per_request") == "regression"
    assert status(a, "cpu_per_request") == "ok"


def test_noop_deploy_no_change(cfg):
    a, _ = run(cfg, vals(), vals(cpu=0.0041, mem_mib=25.5, lat_s=0.0049))
    assert a.verdict == "no_significant_change"
    assert all(c.status in ("ok", "no_data") for c in a.checks)


def test_cpu_is_traffic_normalized(cfg):
    # 2x traffic and 2x CPU → same CPU per request → not a regression
    a, _ = run(cfg, vals(), vals(rps=16, cpu=0.008, err_rps=0.08))
    assert status(a, "cpu_per_request") == "ok"


def test_low_traffic_insufficient(cfg):
    a, _ = run(cfg, vals(rps=1.0), vals(rps=1.0, mem_mib=60))
    assert a.verdict == "insufficient_data"
    assert any("min_requests" in n for n in a.notes)


def test_last_week_suppresses_time_of_day_effect(cfg):
    # worse than right before the rollout, but same as this time last week → not blamed
    a, _ = run(cfg, vals(), vals(lat_s=0.0080), lw_vals=vals(lat_s=0.0079))
    c = next(c for c in a.checks if c.name == "latency_p95")
    assert c.status == "ok" and "last week" in c.note


def test_early_checkpoint_only_publishes_clearly_bad(cfg):
    a, _ = run(
        cfg, vals(), vals(mem_mib=28), checkpoint_s=900, now=T(16), early=True
    )  # +12%: regression, not 2x
    assert a.verdict == "regression" and a.publish is False
    a, _ = run(cfg, vals(), vals(mem_mib=40), checkpoint_s=900, now=T(16), early=True)  # +60%
    assert a.publish is True


def test_oom_is_regression(cfg):
    a, _ = run(cfg, vals(), vals(oom=1.0, restarts=2.0))
    assert status(a, "restarts_oom") == "regression"


def test_right_sizing_on_final(cfg):
    a, _ = run(cfg, vals(), vals(), final=True)
    cpu = next(r for r in a.right_sizing if r.resource == "cpu")
    assert cpu.recommended_request == round(0.004 * 1.2, 4)
    assert cpu.recommended_limit == round(0.004 * 1.3, 4)
    assert cpu.monthly_savings_usd is not None and cpu.monthly_savings_usd > 0
    assert "placeholder" in cpu.basis


def test_warmup_excluded(cfg):
    a, _ = run(cfg, vals(), vals())
    assert a.windows["candidate"].start == T(3).isoformat()  # completed T(1) + 2m warm-up


def test_young_pods_memory_drop_is_not_improvement(cfg):
    a, _ = run(cfg, vals(mem_mib=26), vals(mem_mib=20))
    c = next(c for c in a.checks if c.name == "memory_per_request")
    assert c.status == "ok" and "young" in c.note
    assert a.verdict == "no_significant_change"
