import os
import subprocess
from datetime import UTC, datetime

import pytest

from deploy_impact.checks.periodic import PeriodicReporter
from deploy_impact.metrics.source import Sample
from deploy_impact.publish import narrator as N
from deploy_impact.vcs.gitrefs import LocalGitProvider, code_changes, sha_from_image
from tests.test_analyzer import run, vals


@pytest.fixture
def analysis(cfg):
    a, _ = run(cfg, vals(), vals(mem_mib=60), final=True)
    return a.to_dict()


def test_template_mentions_regression_with_numbers(analysis):
    text = N.TemplateNarrator().narrate(analysis)
    assert "REGRESSION" in text and "Memory per pod" in text and "60 MiB" in text
    assert N.untraceable_numbers(text, analysis) == [], N.untraceable_numbers(text, analysis)


def test_traceability_catches_invented_numbers(analysis):
    assert N.untraceable_numbers("Memory grew by 137.5% to 61.7 MiB", analysis) == ["137.5", "61.7"]
    assert N.untraceable_numbers("Memory went from 25 MiB to 60 MiB (+140%)", analysis) == []


class FakeLLM(N._LLMNarrator):
    def __init__(self, reply=None, exc=None):
        super().__init__("haiku")
        self.reply, self.exc = reply, exc

    def _call(self, system_prompt, user_msg):
        assert "Analyzer output" in user_msg
        if self.exc:
            raise self.exc
        return self.reply


def test_llm_fallbacks(analysis):
    template = N.TemplateNarrator().narrate(analysis)
    assert FakeLLM(exc=TimeoutError()).narrate(analysis) == template
    assert FakeLLM(reply="Memory up 999.9%").narrate(analysis) == template  # invented number
    ok = FakeLLM(reply="Regression: memory per pod 25 → 60 MiB (+140%).").narrate(analysis)
    assert ok.startswith("Regression")


def test_claude_code_narrator_command_and_fallback(analysis, monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["cwd"] = cmd, kw["cwd"]
        raise subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = N.ClaudeCodeNarrator("haiku").narrate(analysis)
    assert out == N.TemplateNarrator().narrate(analysis)
    cmd = seen["cmd"]
    assert cmd[:4] == ["claude", "-p", "--model", "haiku"]
    assert '{"mcpServers":{}}' in cmd and "--strict-mcp-config" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert os.path.basename(seen["cwd"]).startswith("narrator-")


def test_build_narration_input_shared(analysis):
    a = N.build_narration_input(analysis, "focus x")
    assert a == N.build_narration_input(analysis, "focus x") and a.endswith("Focus: focus x")


class DepMetrics:
    def query(self, promql, at):
        dep = lambda ns, d, v: Sample({"namespace": ns, "deployment": d}, v)  # noqa: E731
        if "kubelet_volume_stats_capacity_bytes" in promql:
            return [Sample({"namespace": "db", "persistentvolumeclaim": "data"}, 10 * 2**30)]
        if "deriv(kubelet_volume_stats_used_bytes" in promql:
            return [Sample({"namespace": "db", "persistentvolumeclaim": "data"}, 2**30 / 86400)]
        if "kubelet_volume_stats_used_bytes" in promql:
            return [Sample({"namespace": "db", "persistentvolumeclaim": "data"}, 6 * 2**30)]
        if 'resource="cpu"' in promql:
            return [dep("demo", "podinfo", 1.0), dep("demo", "busy", 0.1)]
        if 'resource="memory"' in promql:
            return [dep("demo", "podinfo", 1024 * 2**20), dep("demo", "busy", 128 * 2**20)]
        if "container_cpu_usage_seconds_total" in promql or "container_cpu:rate5m" in promql:
            return [dep("demo", "podinfo", 0.1), dep("demo", "busy", 0.09)]
        if "container_memory_working_set" in promql:
            return [dep("demo", "podinfo", 100 * 2**20), dep("demo", "busy", 120 * 2**20)]
        if "restarts_total" in promql:
            return [dep("demo", "podinfo", 0.0), dep("demo", "busy", 3.0)]
        if "spec_replicas" in promql:
            return [dep("demo", "podinfo", 2.0), dep("demo", "busy", 1.0)]
        return []


class FakeReportStore:
    def deploy_verdicts_between(self, scope, s, e):
        assert scope.cluster
        return [
            {
                "deployment": "demo/podinfo",
                "new_image": "x:2",
                "state": "completed",
                "verdict": "regression",
                "finished_at": e.isoformat(),
            }
        ]

    def events_between(self, scope, s, e, reasons):
        assert scope.cluster
        return [
            {
                "namespace": "demo",
                "deployment": "busy",
                "pod": "busy-1",
                "reason": "OOMKilled",
                "count": 1,
                "first_seen": "2026-12-31T11:30:00+00:00",
                "last_seen": "2026-12-31T11:30:00+00:00",
            }
        ]

    def deploy_jobs(self, scope, limit=50):
        from types import SimpleNamespace

        if scope.app != "busy":
            return []
        mem = {"name": "memory_per_request", "status": "regression"}
        return [
            SimpleNamespace(
                rollout_completed_at=datetime(2026, 12, 31, 11, 0, tzinfo=UTC),
                state="completed",
                new_image="demo/busy:v2",
                results=[{"analysis": {"checks": [mem]}}],
            )
        ]

    def current_version_since(self, scope):
        return datetime(2026, 12, 31, 11, 0, tzinfo=UTC) if scope.app == "busy" else None


def test_periodic_report_sections(cfg):
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    checks = [
        "utilization_vs_requests",
        "storage_fill_forecast",
        "restarts_oom",
        "deploy_verdicts_summary",
        "top_waste",
        "right_sizing",
        "cost_waste",
    ]
    r = PeriodicReporter(cfg, DepMetrics(), FakeReportStore()).run("t", ["*"], 7 * 86400, now, checks)
    sec = {s["id"]: s for s in r["sections"]}
    util = {row["deployment"]: row for row in sec["utilization_vs_requests"]["rows"]}
    assert util["demo/podinfo"]["cpu_util_pct"] == 10.0
    assert sec["storage_fill_forecast"]["rows"][0]["days_until_full"] == 4.0
    rst = {row["deployment"]: row for row in sec["restarts_oom"]["rows"]}
    assert rst["demo/busy"]["restarts"] == 3 and rst["demo/busy"]["oom_kills"] == 1
    assert sec["deploy_verdicts_summary"]["rows"][0]["verdict"] == "regression"
    assert sec["top_waste"]["rows"][0]["deployment"] == "demo/podinfo"
    rs = {row["deployment"]: row for row in sec["right_sizing"]["rows"]}
    assert sec["right_sizing"]["low_confidence"] == ["demo/busy"]
    assert rs["demo/busy"]["window_reset_by"] == "demo/busy:v2" and rs["demo/busy"]["window"] == "58m"
    assert rs["demo/podinfo"]["confidence"] == "high" and rs["demo/podinfo"]["window"] == "1w"
    assert any("placeholder" in n for n in r["notes"])
    text = N.TemplateNarrator().narrate(r)
    assert "Days until full" in text and "demo/busy" in text


def test_sha_resolution(cfg):
    assert sha_from_image(cfg, "demo/podinfo:v2.0.0-cb7b15a") == "cb7b15a"
    assert sha_from_image(cfg, "reg.io/x/y:v1.4.0-a1b2c3d") == "a1b2c3d"
    assert sha_from_image(cfg, "nginx:latest") is None
    out = code_changes(cfg, "nginx:1", "nginx:2")
    assert "not resolvable" in out["note"]


def test_local_git_provider(tmp_path, cfg):
    r = tmp_path / "src"
    r.mkdir()
    g = lambda *a: subprocess.run(
        ["git", "-C", str(r), *a], check=True, capture_output=True, text=True
    ).stdout.strip()  # noqa: E731
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    (r / "a").write_text("1")
    g("add", "-A")
    g("commit", "-qm", "init")
    a = g("rev-parse", "--short", "HEAD")
    (r / "a").write_text("2")
    g("commit", "-qam", "PAY-12 add cache (#42)")
    b = g("rev-parse", "--short", "HEAD")
    cfg.git.provider, cfg.git.local_path = "local", str(r)
    out = code_changes(cfg, f"x/y:v1.0.0-{a}", f"x/y:v1.1.0-{b}")
    assert [c["title"] for c in out["commits"]] == ["PAY-12 add cache (#42)"]
    assert out["jira_keys"] == ["PAY-12"] and out["prs"] == ["#42"] and out["files"] == ["a"]
    assert LocalGitProvider(str(r)).compare(a, a)["commits"] == []


def test_rolling_window_confidence_levels(cfg):
    from datetime import timedelta

    from deploy_impact.detector.rightsizing import confidence_for, rolling_window
    from deploy_impact.scope import Scope

    assert [confidence_for(timedelta(hours=h), cfg) for h in (2, 30, 100)] == ["low", "medium", "high"]
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    w = rolling_window(cfg, FakeReportStore(), Scope(cluster="c", namespace="demo", app="podinfo"), now)
    assert (w.window_s, w.confidence, w.reset_by) == (7 * 86400, "high", None)
    w = rolling_window(cfg, FakeReportStore(), Scope(cluster="c", namespace="demo", app="busy"), now)
    assert w.confidence == "low" and "deploy review found a CPU/memory change" in w.basis


def test_rolling_window_looks_past_versions_that_never_finished_rolling_out(cfg):
    from datetime import timedelta
    from types import SimpleNamespace

    from deploy_impact.detector.rightsizing import rolling_window
    from deploy_impact.scope import Scope

    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    changed = SimpleNamespace(
        rollout_completed_at=now - timedelta(hours=30),
        state="completed",
        new_image="x:2",
        results=[{"analysis": {"checks": [{"name": "cpu_per_request", "status": "regression"}]}}],
    )
    pending = SimpleNamespace(
        rollout_completed_at=None, state="waiting_for_rollout", new_image="x:3", results=[]
    )
    store = SimpleNamespace(deploy_jobs=lambda scope, limit=50: [changed, pending])
    w = rolling_window(cfg, store, Scope(cluster="c", namespace="demo", app="x"), now)
    assert w.reset_by == "x:2" and w.confidence == "medium"
