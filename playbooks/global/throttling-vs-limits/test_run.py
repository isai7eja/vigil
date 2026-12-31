from playbooks.fake_sdk import FakeSdk, load_run

run = load_run(__file__)


def test_joins_throttling_cpu_and_limits():
    lab = {"pod": "p1", "container": "app"}
    sdk = FakeSdk(
        {"throttling": [(lab, 0.4)], "container_cpu:rate5m": [(lab, 0.19)], "resource_limits": [(lab, 0.2)]}
    )
    assert run(sdk, {"deployment": "podinfo"})["containers"] == [
        {"pod": "p1", "container": "app", "throttled_ratio": 0.4, "cpu_cores": 0.19, "limit_cores": 0.2}
    ]
