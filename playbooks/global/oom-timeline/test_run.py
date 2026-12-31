from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_oom_rows_and_events():
    lab = {"pod": "p1", "container": "app"}
    sdk = FakeSdk(
        {
            "OOMKilled": [(lab, 1.0)],
            "restarts_total": [(lab, 3.0)],
            "working_set": [(lab, 5e8)],
            "resource_limits": [(lab, 5.3e8)],
        },
        events=[{"reason": "BackOff", "message": "restarting"}, {"reason": "Pulled"}],
    )
    out = run(sdk, {"deployment": "podinfo", "window_s": 900})
    assert out["containers"] == [
        {
            "pod": "p1",
            "container": "app",
            "last_reason": "OOMKilled",
            "restarts_in_window": 3.0,
            "working_set_bytes": 5e8,
            "limit_bytes": 5.3e8,
        }
    ]
    assert [e["reason"] for e in out["events"]] == ["BackOff"]


def test_scoped_by_deployment_recorded_working_set_and_window_checked():
    import pytest

    sdk = FakeSdk({})
    run(sdk, {"deployment": "podinfo", "window_s": 900})
    assert all('deployment="podinfo"' in q for q in sdk.queries)
    assert any("deploy_impact:container_memory_working_set:bytes" in q for q in sdk.queries)
    assert not any("container_memory_working_set_bytes" in q for q in sdk.queries)
    with pytest.raises(ValueError, match="window_s"):
        run(sdk, {"deployment": "podinfo", "window_s": 10})
