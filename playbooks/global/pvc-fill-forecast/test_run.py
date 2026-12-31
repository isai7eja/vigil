from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_forecast_rows():
    lab = {"persistentvolumeclaim": "data"}
    sdk = FakeSdk(
        {"max by (persistentvolumeclaim) (deploy_impact": [(lab, 0.8)], "predict_linear": [(lab, 1.1)]}
    )
    assert run(sdk, {"horizon_s": 3600})["pvcs"] == [
        {"pvc": "data", "used_ratio": 0.8, "predicted_ratio_at_horizon": 1.1}
    ]


def test_no_volume_stats_is_explicit():
    assert run(FakeSdk({}), {})["note"]
