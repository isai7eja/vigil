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
