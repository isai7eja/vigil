import pytest

from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def _sdk(pods, rps=(10, 10), cpr=(0.01, 0.01)):
    """pods: [(cpu, [images])]"""
    sdk = FakeSdk({})

    def query(q, cluster_wide=False):
        sdk.queries.append(q)
        if "deployment_requests" in q:
            return [{"labels": {}, "value": rps[1] if "offset" in q else rps[0]}]
        if "cpu_per_request" in q:
            return [{"labels": {}, "value": cpr[1] if "offset" in q else cpr[0]}]
        if q.startswith("count by"):
            return [
                {"labels": {"pod": f"p{i}", "image": im}, "value": 1}
                for i, (_, ims) in enumerate(pods)
                for im in ims
            ]
        if "container_cpu" in q:
            return [{"labels": {"pod": f"p{i}"}, "value": c} for i, (c, _) in enumerate(pods)]
        return []

    sdk.prom.query = query
    return sdk


V1 = ["app:v1", "sidecar:1"]


def test_one_hot_pod_counts_each_pod_once_despite_sidecars():
    out = run(_sdk([(0.9, V1), (0.1, V1), (0.12, V1)]), {"deployment": "podinfo"})
    assert out["pattern"] == "one_hot_pod" and out["spread"]["pods_compared"] == 3


def test_a_rollout_is_not_a_hot_pod():
    out = run(_sdk([(0.9, ["app:v2"]), (0.1, V1), (0.12, V1)]), {"deployment": "podinfo"})
    assert out["pattern"] != "one_hot_pod" and out["spread"]["versions"] == 2


def test_more_traffic_same_cost_vs_last_week():
    sdk = _sdk([(0.3, V1), (0.3, V1)], rps=(20, 10))
    assert run(sdk, {"deployment": "podinfo"})["pattern"] == "more_traffic"
    assert any("offset 1w" in q for q in sdk.queries)


def test_costlier_requests():
    out = run(_sdk([(0.3, V1), (0.3, V1)], cpr=(0.02, 0.01)), {"deployment": "podinfo"})
    assert out["pattern"] == "costlier_requests" and out["cpu_per_request_change_pct"] == 100


def test_too_little_traffic_and_no_data():
    assert (
        run(_sdk([(0.3, V1), (0.3, V1)], rps=(0.01, 0.01)), {"deployment": "podinfo"})["pattern"]
        == "insufficient_data"
    )
    assert (
        run(_sdk([], rps=(None, None), cpr=(None, None)), {"deployment": "podinfo"})["pattern"]
        == "insufficient_data"
    )


def test_inputs_cannot_inject_promql():
    for bad in (
        {"deployment": 'x"} or vector(1) #'},
        {"deployment": "podinfo", "compare_offset": "1h) or (1"},
    ):
        with pytest.raises(ValueError):
            run(_sdk([]), bad)
