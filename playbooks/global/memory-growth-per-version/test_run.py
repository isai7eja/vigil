from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_per_image_growth():
    sdk = FakeSdk(
        {
            "sum by (image) (deploy_impact:container": [({"image": "v2"}, 3e8)],
            "deriv(": [({"image": "v2"}, 5e4)],
            "count by (image)": [({"image": "v2"}, 2.0)],
        }
    )
    out = run(sdk, {"deployment": "podinfo", "window_s": 3600})
    assert out["per_image"] == [{"image": "v2", "last_bytes": 3e8, "growth_bytes_per_s": 5e4, "pods": 2.0}]
    assert all('namespace="demo"' in q for q in sdk.queries)
