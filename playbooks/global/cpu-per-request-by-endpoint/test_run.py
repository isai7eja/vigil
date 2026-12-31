from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_endpoints_sorted_by_traffic():
    sdk = FakeSdk(
        {
            "cpu_per_request": [({}, 0.00086)],
            "histogram_quantile": [
                ({"path": "/b"}, 0.004)
            ],  # first: the p95 query also contains the rps query
            "sum by (namespace, path) (rate": [({"path": "/a"}, 1.0), ({"path": "/b"}, 5.0)],
        }
    )
    out = run(sdk, {"deployment": "podinfo"})
    assert abs(out["cpu_per_request_ms"] - 0.86) < 1e-9 and out["endpoints"][0] == {
        "path": "/b",
        "rps": 5.0,
        "p95_s": 0.004,
    }


def test_no_histogram():
    out = run(FakeSdk({}), {"deployment": "podinfo"})
    assert out["endpoints"] == [] and out["note"]


def test_queries_scope_by_deployment_via_owner_join():
    sdk = FakeSdk({})
    run(sdk, {"deployment": "podinfo"})
    app_queries = [q for q in sdk.queries if "http_request_duration" in q]
    assert app_queries and all(
        'deploy_impact:pod_deployment:info{namespace="demo", deployment="podinfo"}' in q for q in app_queries
    )
    assert "> 0" in app_queries[-1]  # p95 only where there is traffic
