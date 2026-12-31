"""Replays query responses recorded from the kind cluster (Phase 4 step 7). Re-record with `deploy-impact check
--record`; a failing lookup means the PromQL changed and the fixture must be re-recorded."""

from datetime import datetime
from pathlib import Path

import pytest

from deploy_impact.config import parse_duration
from deploy_impact.detector.review import Analyzer, DeployTarget
from deploy_impact.metrics.source import FixtureSource

F = Path(__file__).parent / "fixtures"
CASES = [
    # fixture, old, new, started, completed, window, expected verdict
    (
        "noop_v100_v101",
        "demo/podinfo:v1.0.0-ad89eda",
        "demo/podinfo:v1.0.1-dec4b7d",
        "2026-12-31T16:51:14Z",
        "2026-12-31T16:51:17Z",
        "10m",
        "no_significant_change",
    ),
    (
        "leak_v101_v200",
        "demo/podinfo:v1.0.1-dec4b7d",
        "demo/podinfo:v2.0.0-cb7b15a",
        "2026-12-31T16:59:53Z",
        "2026-12-31T16:59:56Z",
        "1h",
        "regression",
    ),
]


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@pytest.mark.parametrize("name,old,new,started,completed,window,verdict", CASES)
def test_recorded(name, old, new, started, completed, window, verdict):
    from deploy_impact.config import load_config

    cfg = load_config(Path(__file__).parents[1] / "config" / "tasks.yaml")  # real config incl. demo override
    cfg.metrics.series = "raw"  # these fixtures were recorded before the deploy_impact:* rules existed
    path = F / f"{name}.json"
    if not path.exists():
        pytest.skip(f"fixture {name} not recorded")
    at = ts((F / f"{name}.at").read_text().strip())
    t = DeployTarget("demo", "podinfo", old, new, ts(started), ts(completed))
    a = Analyzer(cfg, FixtureSource(path)).analyze_deploy(t, parse_duration(window), at)
    assert a.verdict == verdict, [(c.name, c.status, c.change) for c in a.checks]
    if verdict == "regression":
        assert {c.name for c in a.checks if c.status == "regression"} >= {"memory_per_request"}


def test_recorded_rules_match_raw_queries_on_kind_fixture(capsys):
    """Phase 7.7: every deploy_impact:* series equals the raw Section 4 query within 1% (recorded on kind)."""
    import json

    from deploy_impact.cli import main

    at = (F / "rules_kind.at").read_text().strip()
    ns = [
        "--namespace",
        "demo",
        "--namespace",
        "deploy-impact",
        "--namespace",
        "monitoring",
        "--namespace",
        "argocd",
    ]
    rc = main(["verify-rules", "--fixture", str(F / "rules_kind.json"), "--at", at, *ns])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] and out["worst_diff_pct"] <= 1.0
    assert {r["check"] for r in out["rows"]} == {
        "cpu_cores",
        "memory_bytes",
        "cpu_requests",
        "memory_requests",
    }
    assert len({r["deployment"] for r in out["rows"]}) >= 5
