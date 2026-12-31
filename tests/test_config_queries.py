import re
import time

import pytest

from deploy_impact.config import ConfigError, ConfigHolder, load_config, parse_duration
from deploy_impact.metrics import queries as Q
from tests.conftest import ROOT


def test_config_loads_and_overrides(cfg):
    assert cfg.deploy_review.for_target("payments", "checkout") == ([900, 3600, 21600], 5000)
    assert cfg.deploy_review.for_target("demo", "podinfo")[1] == 2000
    assert cfg.traffic.profile_for("demo", "podinfo").per_pod is True
    assert cfg.traffic.profile_for("x", "y").per_pod is False


@pytest.mark.parametrize(
    "patch,msg",
    [
        ("checkpoints: [15m, 1h] ", "checkpoints: [1h, 15m] "),
        ('schedule: "0 9 * * 1-5"', 'schedule: "not a cron"'),
        ("checks: [right_sizing, cost_waste]", "checks: [right_sizing, nope]"),
    ],
)
def test_invalid_config_has_clear_error(tmp_path, patch, msg):
    src = (ROOT / "config" / "tasks.yaml").read_text()
    assert patch in src
    p = tmp_path / "t.yaml"
    p.write_text(src.replace(patch, msg, 1))
    with pytest.raises(ConfigError) as e:
        load_config(p)
    assert "invalid config" in str(e.value)


def test_hot_reload_keeps_old_config_on_bad_edit(tmp_path):
    src = (ROOT / "config" / "tasks.yaml").read_text()
    p = tmp_path / "t.yaml"
    p.write_text(src)
    h = ConfigHolder(p)
    assert h.get().deploy_review.min_requests == 2000
    time.sleep(0.01)
    p.write_text(src.replace("min_requests: 2000", "min_requests: 10"))
    assert h.get().deploy_review.min_requests == 10
    time.sleep(0.01)
    p.write_text("deploy_review: [")
    assert h.get().deploy_review.min_requests == 10
    assert h.last_error


def test_durations():
    assert parse_duration("15m") == 900 and parse_duration("7d") == 604800
    with pytest.raises(ValueError):
        parse_duration("1y")


ALL = [Q.version_pods("ns", "dep", "demo/x:v1.0.0-abc1234", 600, "1m")] + [
    q
    for s in (Q.series_for(False, "5m"), Q.series_for(True, "5m"))
    for q in (
        Q.cpu_cores("ns", Q.pods_regex(["a-1"]), 600, "1m", s),
        Q.memory_per_pod_avg("ns", Q.pods_regex(["a-1"]), 600, s),
        Q.memory_per_pod_quantile("ns", "^(a)$", 600, "1m", 0.95, s),
        Q.memory_per_pod_peak("ns", "^(a)$", 600, "1m", s),
        Q.cpu_per_pod_quantile("ns", "^(a)$", 600, "1m", s, 0.95),
        Q.cpu_per_pod_peak("ns", "^(a)$", 600, "1m", s),
        Q.throttling_ratio("ns", "^(a)$", 600, "1m", s),
        Q.dep_cpu_usage_avg('namespace!=""', 600, "1m", s),
        Q.dep_mem_usage_avg('namespace!=""', 600, "1m", s),
        Q.dep_mem_usage_quantile('namespace!=""', 600, "1m", 0.95, s),
    )
]


@pytest.mark.parametrize("promql", ALL)
def test_metric_rules(promql):
    assert "container_memory_usage_bytes" not in promql
    for sel in re.findall(r"(?<![a-z_])container_[a-z_]+\{[^}]*\}", promql):
        assert 'container!=""' in sel and 'container!="POD"' in sel, sel
    # counters only inside rate()
    for m in re.finditer(r"container_cpu_[a-z_]+_total\{", promql):
        assert promql[max(0, m.start() - 5) : m.start()] == "rate(", promql
    # pod → deployment through owners, never name prefixes
    assert 'pod=~"dep' not in promql


def test_escaping():
    r = Q.pods_regex(["podinfo-6f9-abc", "x.y"])
    assert r == "^(podinfo\\\\-6f9\\\\-abc|x\\\\.y)$"
    assert Q.ns_selector(["*"], ["kube-system"]) == 'namespace!~"^(kube\\\\-system)$"'
    assert "docker\\\\.io" in Q.image_regex("docker.io/demo/x:1")
    assert "demo/x:1" in Q.image_regex("docker.io/demo/x:1").replace("\\\\", "")
