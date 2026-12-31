from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_endpoints_sorted_by_traffic():
    sdk = FakeSdk(
        {
            "cpu_per_request": [({}, 0.86)],
            "sum by (path) (rate": [({"path": "/a"}, 1.0), ({"path": "/b"}, 5.0)],
            "histogram_quantile": [({"path": "/b"}, 0.004)],
        }
    )
    out = run(sdk, {"deployment": "podinfo"})
    assert out["cpu_per_request_ms"] == 0.86 and out["endpoints"][0] == {
        "path": "/b",
        "rps": 5.0,
        "p95_s": 0.004,
    }


def test_no_histogram():
    out = run(FakeSdk({}), {"deployment": "podinfo"})
    assert out["endpoints"] == [] and out["note"]
