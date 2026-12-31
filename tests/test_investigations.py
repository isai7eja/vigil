"""Phase 8.5/8.6/8.7/8.9: investigation jobs end to end with a scripted agent (no LLM): lifecycle states,
budgets, the self-check gate, the evidence validator in the loop, and the Block Kit file output."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deploy_impact.artifacts.store import FilesystemArtifactStore
from deploy_impact.detector.flags import Flag
from deploy_impact.harness.investigate import Endpoints, Investigator, enqueue, file_publisher
from deploy_impact.harness.runner import ClaudeCliRunner, RunResult, render_mcp_config
from deploy_impact.scope import Scope
from deploy_impact.tools.evidence import EvidenceRecorder
from deploy_impact.tools.selfcheck import SelfCheckResult
from deploy_impact.tools.server import RunSpec
from deploy_impact.tools.toolbox import ToolBox

from .conftest import ROOT
from .test_tools import MEM, NOW, FakeEvents, FakeGit, FakeKube, FakeRange, FakeStore

SCOPE = Scope(cluster="kind", namespace="demo", app="podinfo")


def _flag() -> Flag:
    return Flag(trigger="scan_anomaly", family="memory", scope=SCOPE, metric="memory_per_request",
                observed_at=NOW, summary="memory_per_request anomalous for 3 scans", facts={"value": 31.2})  # fmt: skip


class ScriptedRunner:
    """Plays an agent: calls real tools through a ToolBox bound to the run file, then submits."""

    name = "scripted"

    def __init__(self, cfg, artifacts, profiles, script, cost=0.02):
        self.cfg, self.artifacts, self.profiles, self.script, self.cost = (
            cfg,
            artifacts,
            profiles,
            script,
            cost,
        )
        self.briefs = []

    def run(self, brief, run_file: Path) -> RunResult:
        spec = RunSpec.model_validate_json(run_file.read_text())
        self.briefs.append(brief)
        from deploy_impact.tools.toolbox import ToolContext

        box = ToolBox(
            ToolContext(
                cfg=self.cfg, scope=spec.scope,
                recorder=EvidenceRecorder(self.artifacts, spec.scope, spec.job_id, spec.run_id),
                artifacts=self.artifacts, profiles=self.profiles, metrics=FakeRange(), events=FakeEvents(),
                kube=FakeKube(), store=FakeStore(), kubectl=lambda a: None, git=lambda r: FakeGit(),
                retention_s=None, now=lambda: NOW,
            )
        )  # fmt: skip
        err = self.script(box)
        return RunResult('{"type":"result"}\n', 5, self.cost, err, "scripted", "test-model")


def _leak_found(box: ToolBox) -> None:
    mem = box.promql_query(MEM, start="now-30m", step="60s")
    box.render_chart([mem["evidence_id"]], "memory", markers=[{"at": "now-20m", "label": "leak on"}])
    box.submit_findings(
        {"summary": "Working set rose to 300 MiB with no deploy.",
         "findings": [{"claim": "v2 pods reached 300 MiB", "severity": "high", "evidence_ids": [mem["evidence_id"]],
                       "numbers": [{"name": "working_set", "value": 300, "unit": "MiB"}]},
                      {"claim": "heap grew 75 MiB per hour", "severity": "medium",
                       "evidence_ids": [mem["evidence_id"]]}],
         "next_steps": ["check the feature flag ConfigMap"]}
    )  # fmt: skip


@pytest.fixture
def setup(cfg, store, tmp_path):
    from deploy_impact.discovery.profiles import ProfileStore

    cfg.publishers["file"].model_extra["dir"] = str(tmp_path / "published")
    cfg.artifacts.profiles_root = str(tmp_path / "profiles")
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    profiles = ProfileStore(tmp_path / "profiles")
    profiles.write_app(SCOPE, {"slack_channel": "#team-podinfo"})

    def make(script, check=SelfCheckResult(ok=True), cost=0.02, now=lambda: NOW):
        runner = ScriptedRunner(cfg, artifacts, profiles, script, cost)
        inv = Investigator(cfg, store, artifacts, runner, Endpoints("sqlite://", "http://prom", "config/tasks.yaml"),
                           selfcheck=lambda: check, publish=file_publisher(cfg, artifacts), now=now)  # fmt: skip
        return inv, runner

    return make, artifacts, store


def test_published_with_only_validated_findings_and_block_kit(setup):
    make, artifacts, store = setup
    inv, runner = make(_leak_found)
    job = enqueue(store, _flag(), None, NOW)
    done = inv.run_once("w1")
    assert done.id == job.id and done.state == "published"
    findings = json.loads(
        artifacts.read_bytes(
            next(
                r
                for r in artifacts.list(SCOPE, "investigations", job.id)
                if r.endswith("findings.json") and "submitted" not in r
            )
        )
    )
    assert [f["claim"] for f in findings["findings"]] == ["v2 pods reached 300 MiB"]
    assert len(findings["dropped"]) == 1  # "75 MiB per hour" is not in the evidence
    msg = json.loads(
        artifacts.read_bytes(
            next(
                r for r in artifacts.list(SCOPE, "investigations", job.id) if r.endswith("slack_message.json")
            )
        )
    )
    assert msg["channel"] == "#team-podinfo"
    text = json.dumps(msg)
    assert (
        "300 MiB" in text
        and "75 MiB" not in text
        and "charts/01.png" in json.dumps(msg["attachments_to_upload"])
    )
    assert runner.briefs[0]["facts"] == {"value": 31.2} and runner.briefs[0]["prompt_version"] == "2"
    rec = store.get(job.id).results[0]
    assert rec["cost_usd"] == 0.02 and rec["prompt_version"] == "2" and rec["transcript"].endswith(".jsonl")


def test_no_valid_findings_means_no_findings(setup):
    make, _, store = setup

    def fabricate(box):
        mem = box.promql_query(MEM)
        box.submit_findings({"summary": "x", "findings": [{"claim": "reached 999 MiB", "severity": "high",
                             "evidence_ids": [mem["evidence_id"]], "numbers": [{"name": "m", "value": 999, "unit": "MiB"}]}]})  # fmt: skip

    inv, _ = make(fabricate)
    enqueue(store, _flag(), None, NOW)
    assert inv.run_once("w1").state == "no_findings"


def test_self_check_failure_rejects_without_running_the_agent(setup):
    make, _, store = setup
    inv, runner = make(
        _leak_found, check=SelfCheckResult(ok=False, violations=["demo: write verbs ['patch']"])
    )
    enqueue(store, _flag(), None, NOW)
    job = inv.run_once("w1")
    assert job.state == "rejected" and "patch" in job.error and runner.briefs == []


def test_daily_budget_exhausted_records_budget_exceeded(setup, cfg):
    make, _, store = setup
    cfg.investigations.daily_budget_usd = 0.03
    inv, runner = make(_leak_found, cost=0.02)
    for _ in range(3):
        enqueue(store, _flag(), None, NOW)
    states = [inv.run_once("w1").state for _ in range(3)]
    assert states == ["published", "published", "budget_exceeded"]
    assert len(runner.briefs) == 2


def test_runner_error_retries_then_fails(setup, cfg):
    make, _, store = setup
    clock = [NOW]
    inv, runner = make(lambda box: "claude exit 1: boom", now=lambda: clock[0])
    job = enqueue(store, _flag(), None, NOW)
    states = []
    while (j := inv.run_once("w1")) is not None:
        states.append(j.state)
        if j.state != "queued":
            break
        assert inv.run_once("w1") is None  # not due again until the backoff has passed
        clock[0] += timedelta(seconds=cfg.investigations.retry_backoff_s)
    assert states == ["queued", "queued", "failed"]
    assert len({r["run_id"] for r in store.get(job.id).results}) == 3  # each attempt gets a new run id


def test_submission_from_an_earlier_run_is_ignored(setup):
    make, artifacts, store = setup
    first = {"done": False}

    def submit_then_crash(box):
        if not first["done"]:
            first["done"] = True
            _leak_found(box)
            return "claude exit 1: crashed after submit"  # submitted, so the run still counts
        return "claude exit 1: no submit"

    inv, _ = make(submit_then_crash)
    enqueue(store, _flag(), None, NOW)
    assert inv.run_once("w1").state == "published"


def test_claude_cli_command_is_mcp_only(cfg, tmp_path):
    r = ClaudeCliRunner(cfg, "config/tasks.yaml")
    argv = r.argv(tmp_path / "mcp.json", tmp_path / "prompt.md")
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv and argv[argv.index("--allowedTools") + 1] == "mcp__deploy_impact__*"
    assert argv[argv.index("--max-turns") + 1] == str(cfg.investigations.max_turns)
    assert "--dangerously-skip-permissions" not in argv
    run_file = tmp_path / "run.json"
    run_file.write_text("{}")
    cfg.investigations.agent_kubeconfig = "dev/kubeconfig-agent"
    out = render_mcp_config(
        cfg, ROOT / "config/agent-mcp.json", run_file, "config/tasks.yaml", tmp_path / "m.json"
    )
    server = json.loads(out.read_text())["mcpServers"]["deploy_impact"]
    assert server["args"][-2:] == ["--run", str(run_file.resolve())]
    assert server["env"]["KUBECONFIG"].endswith("dev/kubeconfig-agent")


def test_cli_result_parsing(cfg):
    r = ClaudeCliRunner(cfg, "config/tasks.yaml")
    out = "\n".join([json.dumps({"type": "system"}), json.dumps({"type": "result", "subtype": "success",
                     "is_error": False, "num_turns": 7, "total_cost_usd": 0.0123, "result": "done"})])  # fmt: skip
    res = r._result(out, "", 0, 1.0)
    assert (res.turns, res.cost_usd, res.error, res.budget_exceeded) == (7, 0.0123, None, False)
    over = json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "num_turns": 3})
    assert r._result(over, "", 1, 1.0).budget_exceeded


def test_queue_respects_concurrency(setup, cfg):
    make, _, store = setup
    cfg.investigations.max_concurrent = 1
    inv, _ = make(_leak_found)
    a = enqueue(store, _flag(), None, NOW)
    enqueue(store, _flag(), None, NOW + timedelta(seconds=1))
    inv, _ = make(_leak_found, now=lambda: NOW + timedelta(seconds=2))
    held = store.claim_investigation("other-worker", timedelta(minutes=10), NOW)
    assert held.id == a.id
    waiting = inv.run_once("w1")
    assert waiting.state == "queued" and waiting.lease_owner is None
    assert waiting.attempts == 0  # waiting for a slot does not use up an attempt
    assert waiting.next_run_at > NOW + timedelta(seconds=2)


def test_crashing_runner_is_recorded_and_retried(setup):
    make, _, store = setup

    def crash(box):
        raise OSError("claude binary vanished")

    inv, _ = make(crash)
    job = enqueue(store, _flag(), None, NOW)
    j = inv.run_once("w1")
    assert j.state == "queued" and j.attempts == 1
    rec = store.get(job.id).results[-1]
    assert "runner raised" in rec["error"] and rec["cost_estimated"] is True


def test_claim_counts_attempts_so_crashed_workers_cannot_loop(setup, store):
    make, _, _ = setup
    inv, _ = make(_leak_found, now=lambda: NOW + timedelta(minutes=10))
    job = enqueue(store, _flag(), None, NOW)
    for i in range(3):  # three workers die mid-run; each lease then expires
        assert store.claim_investigation(f"dead-{i}", timedelta(seconds=1), NOW + timedelta(minutes=i))
    assert store.get(job.id).attempts == 3
    j = inv.run_once("w1")
    assert j.state == "failed" and "attempts" in j.error


def test_publish_failure_is_stored_on_the_job(setup, cfg, store):
    make, artifacts, _ = setup
    inv, _ = make(_leak_found)

    def broken(*a):
        raise ConnectionError("slack down")

    inv.publish = broken
    enqueue(store, _flag(), None, NOW)
    j = inv.run_once("w1")
    assert j.state == "published" and "publish failed" in j.error


def test_unknown_cost_is_charged_at_the_run_maximum(cfg):
    from deploy_impact.harness.runner import ClaudeCliRunner

    r = ClaudeCliRunner(cfg, "config/tasks.yaml")._result("", "timed out after 10m", -1, 600.0)
    assert r.cost_usd == cfg.investigations.max_budget_usd_per_run and r.cost_estimated and r.error


def test_dispatcher_accept_enqueues_once_per_cooldown(cfg, store, tmp_path):
    from deploy_impact.detector.dispatch import FlagDispatcher

    d = FlagDispatcher(lambda: cfg, store, None, on_accept=lambda f, ref: enqueue(store, f, ref, NOW))
    outcomes = [d.submit(_flag(), NOW + timedelta(minutes=i)) for i in range(3)]
    assert outcomes == ["accepted", "deduped", "deduped"]
    assert len([j for j in store.list_jobs(type_="investigation")]) == 1


def test_brief_and_prompt_version():
    from deploy_impact.harness.brief import build_brief, prompt_version

    b = build_brief(_flag(), "job-1", prompt_version((ROOT / "config/prompts/investigator.md").read_text()))
    assert b["prompt_version"] == "2" and b["scope"]["app"] == "podinfo" and "oom-timeline" in b["playbooks"]
    assert datetime.fromisoformat(b["observed_at"]) == NOW.astimezone(UTC)


def test_mcp_server_that_failed_to_start_is_a_runner_error(cfg):
    r = ClaudeCliRunner(cfg, "config/tasks.yaml")
    out = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "mcp_servers": [{"name": "deploy_impact", "status": "failed"}]}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "no tools"}),
    ])  # fmt: skip
    assert r._result(out, "", 0, 1.0).error == "MCP tool server deploy_impact failed"


def test_block_kit_escapes_agent_text():
    from deploy_impact.publish.blockkit import esc

    assert esc("<!channel> ping <@U123> & <http://evil|click>") == (
        "&lt;!channel&gt; ping &lt;@U123&gt; &amp; &lt;http://evil|click&gt;"
    )
