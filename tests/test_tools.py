"""Phase 8.1/8.2/8.7: agent tools tested directly (no LLM): scope checks, limits, evidence, kubectl allowlist,
redaction, and the evidence validator."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from deploy_impact.artifacts.store import FilesystemArtifactStore
from deploy_impact.discovery.profiles import ProfileStore
from deploy_impact.events.source import K8sEvent
from deploy_impact.metrics.source import RangeSeries
from deploy_impact.scope import Scope
from deploy_impact.tools.evidence import EvidenceRecorder, load_evidence
from deploy_impact.tools.findings import FindingsIn, brief_backing, validate_findings
from deploy_impact.tools.kubectl import KubectlRejected, KubectlResult, check_args, redact
from deploy_impact.tools.promql_guard import PromQLRejected, check_range, check_scope
from deploy_impact.tools.toolbox import ToolBox, ToolContext, ToolError

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
SCOPE = Scope(cluster="kind", namespace="demo", app="podinfo")
MEM = 'deploy_impact:deployment_memory:sum{namespace="demo", deployment="podinfo"}'


class FakeRange:
    def __init__(self):
        self.calls = []

    def query_range(self, promql, start, end, step_s):
        self.calls.append((promql, start, end, step_s))
        base = start.timestamp()
        return [
            RangeSeries({"image": "v1"}, [(base, 100e6), (base + step_s, 120e6)]),
            RangeSeries({"image": "v2"}, [(base, 150e6), (base + step_s, 314572800.0)]),
        ]


class FakeEvents:
    name = "collector"

    def events(self, scope, start, end, reasons):
        assert scope == SCOPE
        return [
            K8sEvent(cluster="kind", namespace="demo", kind="Pod", pod="podinfo-abc", deployment="podinfo",
                     reason="OOMKilled", count=3, first_seen=NOW - timedelta(minutes=5), last_seen=NOW)
        ]  # fmt: skip


class FakeKube:
    def rollout_history(self, ns, dep):
        return [{"replicaset": "podinfo-1", "revision": 7, "images": ["demo/podinfo:v2.0.0-cb7b15a"]}]

    def pod_status(self, ns, dep):
        return [{"pod": "podinfo-abc", "containers": [{"name": "podinfo", "restarts": 4}]}]


class FakeStore:
    def deploy_jobs(self, scope, limit=50):
        return []


class FakeGit:
    def compare(self, a, b):
        return {"commits": [{"sha": b, "title": "add cache"}], "files": ["cache.go"],
                "url": f"https://github.com/acme/podinfo/compare/{a}...{b}"}  # fmt: skip

    def read_file(self, sha, path, max_bytes):
        return "API_TOKEN=supersecretvalue\nfunc main() {}\n"


@pytest.fixture
def box(cfg, tmp_path):
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    profiles = ProfileStore(tmp_path / "profiles")
    profiles.write_environment("kind", {"retention_s": 1296000})
    profiles.write_app(SCOPE, {"repo": "acme/podinfo", "containers": ["podinfo"]})
    profiles.write_app(Scope(cluster="kind", namespace="other", app="billing"), {})
    calls = []

    def kubectl(args):
        calls.append(args)
        return KubectlResult(["kubectl", *args], 0, "NAME READY\npodinfo-abc 1/1\n", False, 0.1)

    ctx = ToolContext(
        cfg=cfg, scope=SCOPE, recorder=EvidenceRecorder(artifacts, SCOPE, "inv-1", "run-1"), artifacts=artifacts,
        profiles=profiles, metrics=FakeRange(), events=FakeEvents(), kube=FakeKube(), store=FakeStore(),
        kubectl=kubectl, git=lambda repo: FakeGit(), retention_s=1296000, now=lambda: NOW,
    )  # fmt: skip
    b = ToolBox(ctx)
    b.kubectl_calls = calls  # type: ignore[attr-defined]
    return b


# --- PromQL scope guard ---


def test_promql_guard_accepts_namespaced_queries_and_rejects_everything_else():
    ok = (
        'sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{namespace="demo", container!=""}[5m]))'
        ' / on() group_left sum(kube_pod_info{namespace="demo"})'
    )
    assert [s.metric for s in check_scope(ok, "demo", False, ["node_"])] == [
        "container_cpu_usage_seconds_total",
        "kube_pod_info",
    ]
    for bad in [
        "up",
        "sum(container_memory_working_set_bytes)",
        'x{namespace=~"demo|kube-system"}',
        'x{namespace="other"}',
        'x{namespace!="demo"}',
        '{job="a"}',
        'x{namespace="demo"} or y',
        'node_load1{namespace="demo"} + container_memory_working_set_bytes',
    ]:
        with pytest.raises(PromQLRejected):
            check_scope(bad, "demo", False, ["node_"])


def test_promql_comments_and_recording_rules_cannot_hide_scope():
    hidden = 'x{namespace="demo"} # \'\nor y{namespace="kube-system"} # \''
    with pytest.raises(PromQLRejected, match="comments"):
        check_scope(hidden, "demo", False, ["node_"])
    with pytest.raises(PromQLRejected):
        check_scope(
            "node_namespace_pod_container:container_memory_working_set_bytes", "demo", True, ["node_"]
        )
    # a `}` inside a label value is not the end of the selector
    sels = check_scope('http_requests_total{namespace="demo", path="/users/{id}"}', "demo", False, ["node_"])
    assert sels[0].label("path") == [("=", "/users/{id}")]
    with pytest.raises(PromQLRejected):  # raw backtick strings have no escapes
        check_scope('x{namespace="demo"} or y{a=`\\`} or z', "demo", False, ["node_"])


def test_node_metrics_need_cluster_wide_and_a_node_prefix():
    with pytest.raises(PromQLRejected):
        check_scope("node_memory_MemAvailable_bytes", "demo", False, ["node_"])
    check_scope("node_memory_MemAvailable_bytes", "demo", True, ["node_"])
    with pytest.raises(PromQLRejected):  # cluster_wide does not open other namespaces' containers
        check_scope("container_memory_working_set_bytes", "demo", True, ["node_"])


def test_range_caps():
    check_range(NOW - timedelta(hours=1), NOW, 15, 86400, 11000)
    with pytest.raises(PromQLRejected, match="retention"):
        check_range(NOW - timedelta(days=2), NOW, 3600, 86400, 11000)
    with pytest.raises(PromQLRejected, match="points"):
        check_range(NOW - timedelta(days=1), NOW, 1, None, 11000)


# --- tools ---


def test_promql_tool_records_evidence_and_returns_summary(box):
    r = box.promql_query(MEM, start="now-30m", step="60s")
    assert r["evidence_id"].startswith("ev_")
    assert r["series"][1]["last"] == 314572800.0
    promql, start, end, step = box.ctx.metrics.calls[0]
    assert (end - start, step) == (timedelta(minutes=30), 60)
    ev = load_evidence(box.ctx.artifacts, SCOPE, "inv-1", "run-1")[r["evidence_id"]]
    assert ev.kind == "promql_range" and 314572800.0 in ev.numbers and ev.params["query"] == MEM


def test_promql_tool_rejects_out_of_scope_and_audits_it(box):
    with pytest.raises(ToolError, match="namespace"):
        box.promql_query('container_memory_working_set_bytes{namespace="billing"}')
    audit = box.ctx.artifacts.list(SCOPE, "investigations", "inv-1/audit")
    assert len(audit) == 1 and "promql_query_rejected" in audit[0]
    assert box.ctx.metrics.calls == []


def test_app_tools_are_scope_checked(box):
    assert box.get_app_profile()["profile"]["repo"] == "acme/podinfo"
    with pytest.raises(ToolError, match="outside"):
        box.get_app_profile("billing")
    with pytest.raises(ToolError):
        box.get_pod_status("../../etc")
    assert box.get_pod_status()["pods"][0]["containers"][0]["restarts"] == 4
    assert box.get_k8s_events(since="now-1h")["events"][0]["reason"] == "OOMKilled"
    assert box.get_rollout_history()["replicasets"][0]["revision"] == 7


def test_git_tools_validate_refs_and_redact(box):
    r = box.git_compare("dec4b7d", "cb7b15a")
    assert r["url"].endswith("dec4b7d...cb7b15a")
    with pytest.raises(ToolError, match="sha"):
        box.git_compare("--upload-pack=evil", "cb7b15a")
    with pytest.raises(ToolError, match="path"):
        box.git_read_file("cb7b15a", "../../secrets")
    assert "supersecretvalue" not in box.git_read_file("cb7b15a", "main.go")["content"]


def test_chart_from_evidence(box):
    r = box.promql_query(MEM, start="now-30m", step="60s")
    c = box.render_chart([r["evidence_id"]], "memory by image", markers=[{"at": "now-10m", "label": "v2"}])
    png = box.ctx.artifacts.read_bytes(c["chart"])
    assert png[:4] == b"\x89PNG" and c["series_drawn"] == 2
    with pytest.raises(ToolError):
        box.render_chart(["ev_missing"], "x")


def test_save_note_marks_agent_written(box):
    box.save_note("leak appears only with cache enabled; token=abc PASSWORD=hunter2")
    notes = (box.ctx.profiles.app_dir(SCOPE) / "notes.md").read_text()
    assert "_agent-written (inv-1, 2027-01-01)_" in notes and "hunter2" not in notes


def test_submit_findings_checks_shape(box):
    with pytest.raises(ToolError, match="contract"):
        box.submit_findings({"summary": "x", "findings": [{"claim": "y", "severity": "critical"}]})
    box.submit_findings({"summary": "x", "findings": []})
    assert box.submitted is not None


# --- kubectl (plan 2.16 layer 3) ---

ALLOWED = [
    "get pods",
    "kubectl get pods -o wide",
    "get pods -n demo",
    "describe deploy/podinfo",
    "logs deploy/podinfo --tail=50",
    "top pods",
    "events",
    "rollout history deploy/podinfo",
    "rollout status deploy/podinfo",
    "auth can-i --list",
    "get nodes",
]
DENIED = [
    "delete pod podinfo-abc",
    "exec -it podinfo-abc -- sh",
    "scale deploy/podinfo --replicas=0",
    "rollout restart deploy/podinfo",
    "rollout undo deploy/podinfo",
    "apply -f x.yaml",
    "create ns x",
    "edit deploy/podinfo",
    "patch deploy podinfo -p {}",
    "label pod x a=b",
    "annotate pod x a=b",
    "set image deploy/podinfo a=b",
    "cordon node1",
    "drain node1",
    "taint nodes node1 a=b:NoSchedule",
    "cp podinfo-abc:/etc/passwd /tmp/x",
    "attach podinfo-abc",
    "port-forward podinfo-abc 8080",
    "proxy",
    "debug node/node1",
    "autoscale deploy/podinfo --max=3",
    "replace -f x.yaml",
    "get pods | grep x",
    "get pods; delete pod x",
    "get pods && delete pod x",
    "get pods $(whoami)",
    "get pods `whoami`",
    "get pods > /tmp/out",
    "get pods $HOME",
    "get secrets",
    "get secret/db",
    "describe pods,secrets",
    "get pods -n kube-system",
    "get pods --namespace=kube-system",
    "get pods -A",
    "get pods --all-namespaces",
    "logs -f podinfo-abc",
    "get pods -w",
    "get --raw /api/v1/namespaces/demo/secrets",
    "get pods --as=system:admin",
    "get pods --token=abc",
    "get pods --context=prod",
    "get pods --server=https://evil",
    "get -f manifest.yaml",
    # reviewer bypasses (pflag shorthand, bundled flags, file-writing globals, secrets not in position 1)
    "get pods -n demo -nkube-system",
    "get pods -nkube-system",
    "get pods -Aowide",
    "get pods -RA",
    "logs -pf podinfo-abc",
    "get pods --profile=cpu --profile-output=/tmp/x",
    "get pods --cache-dir=/tmp/x",
    "get -o yaml pods,secrets",
    "get secrets.v1",
    "get pods --namespace kube-system",
]


@pytest.mark.parametrize("cmd", ALLOWED)
def test_kubectl_allows_read_verbs_pinned_to_namespace(cmd):
    args = check_args(cmd, "demo")
    assert args[0] != "kubectl"
    assert "--namespace=demo" in args or "-n" in args


@pytest.mark.parametrize("cmd", DENIED)
def test_kubectl_rejects_writes_exec_shell_and_scope_escapes(cmd):
    with pytest.raises(KubectlRejected):
        check_args(cmd, "demo")


def test_kubectl_tool_audits_rejections_and_runs_allowed(box):
    with pytest.raises(ToolError):
        box.kubectl("delete pod podinfo-abc")
    r = box.kubectl("get pods")
    assert r["exit_code"] == 0 and box.kubectl_calls == [["get", "pods", "--namespace=demo"]]
    audit = [
        json.loads(box.ctx.artifacts.read_bytes(a))
        for a in box.ctx.artifacts.list(SCOPE, "investigations", "inv-1/audit")
    ]
    assert [a["kind"] for a in audit] == ["kubectl_rejected", "kubectl"]
    assert audit[0]["params"]["command"] == "delete pod podinfo-abc"


def test_redaction_masks_secret_like_values():
    text = (
        "DB_PASSWORD=hunter2\n"
        "  API_KEY:  abc123\n"
        "Authorization: Bearer abcdefghijklmnop\n"
        '{"name": "GITHUB_TOKEN", "value": "ghp_xxxxxxxx"}\n'
        "- name: AWS_SECRET_ACCESS_KEY\n  value: zzzz\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----\n"
        "PATH=/usr/bin\n"
    )
    cut = redact("-----BEGIN PRIVATE KEY-----\nMIIEsecretpart")  # truncated before its END line
    assert "MIIEsecretpart" not in cut
    out = redact(text)
    for secret in ["hunter2", "abc123", "abcdefghijklmnop", "ghp_xxxxxxxx", "zzzz", "MIIE"]:
        assert secret not in out
    assert "PATH=/usr/bin" in out


# --- evidence validator (plan 2.9, Phase 8.7 acceptance) ---


def test_validator_drops_fabricated_number_and_unbacked_claim(box):
    mem = box.promql_query(MEM, start="now-30m", step="60s")
    git = box.git_compare("dec4b7d", "cb7b15a")
    sub = FindingsIn.model_validate(
        {
            "summary": "v2 working set rose to 300 MiB.",
            "findings": [
                {"claim": "v2 memory reached 300 MiB, v1 stayed at 120 MB", "severity": "high",
                 "evidence_ids": [mem["evidence_id"]],
                 "numbers": [{"name": "v2_mem", "value": 300, "unit": "MiB"},
                             {"name": "v1_mem", "value": 120, "unit": "MB"}]},
                {"claim": "v2 memory reached 512 MiB", "severity": "high",  # fabricated
                 "evidence_ids": [mem["evidence_id"]], "numbers": [{"name": "m", "value": 512, "unit": "MiB"}]},
                {"claim": "the cache change leaks connections", "severity": "medium", "evidence_ids": []},
                {"claim": "OOM kills started", "severity": "high", "evidence_ids": ["ev_madeup"]},
                {"claim": "latency rose by 47 ms", "severity": "low", "evidence_ids": [mem["evidence_id"]]},
            ],
            "suspected_changes": [
                {"url": git["url"], "reason": "adds cache"},
                {"url": "https://github.com/acme/podinfo/pull/999", "reason": "invented"},
            ],
            "next_steps": ["raise the limit to 900 MiB", "check the cache eviction path"],
        }
    )  # fmt: skip
    nums, links = brief_backing({"facts": {"z": 9.1}})
    ev = load_evidence(box.ctx.artifacts, SCOPE, "inv-1", "run-1")
    v = validate_findings(sub, ev, nums, links, tolerance=0.01, exempt_max_int=10)
    assert [f.claim for f in v.findings] == ["v2 memory reached 300 MiB, v1 stayed at 120 MB"]
    assert [c.url for c in v.suspected_changes] == [git["url"]]
    assert v.next_steps == ["check the cache eviction path"]
    assert v.summary == "v2 working set rose to 300 MiB."
    assert len(v.dropped) == 6


def test_validator_ignores_evidence_from_other_runs(box, tmp_path):
    mem = box.promql_query(MEM, start="now-30m", step="60s")
    other = load_evidence(box.ctx.artifacts, SCOPE, "inv-1", "run-2")
    sub = FindingsIn.model_validate(
        {
            "summary": "s",
            "findings": [{"claim": "c", "severity": "info", "evidence_ids": [mem["evidence_id"]]}],
        }
    )
    assert not validate_findings(sub, other, [], [], 0.01, 10).has_findings


# --- MCP server wiring ---


def test_mcp_server_exposes_tools_and_returns_tool_errors(box):
    import anyio

    from deploy_impact.tools.server import TOOLS, build_server

    server = build_server(box)

    from mcp.server.mcpserver.exceptions import ToolError as McpToolError

    async def go():
        tools = await server.list_tools()
        ok = await server.call_tool("promql_query", {"query": MEM, "start": "now-30m", "step": "60s"})
        with pytest.raises(McpToolError, match="not allowed"):  # surfaces to the agent as an is_error result
            await server.call_tool("kubectl", {"command": "delete pod podinfo-abc"})
        return tools, ok

    tools, ok = anyio.run(go)
    assert sorted(t.name for t in tools) == sorted(n for n, _, _ in TOOLS)
    assert all(t.annotations and t.annotations.destructive_hint is False for t in tools)
    assert "ev_" in json.dumps(ok, default=str)


def test_agent_identity_fails_closed(tmp_path, monkeypatch):
    from deploy_impact.tools.kube import AgentIdentityMissing, AgentKubeReader, agent_kubeconfig

    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(AgentIdentityMissing, match="no agent identity"):
        agent_kubeconfig(None)
    with pytest.raises(AgentIdentityMissing, match="does not exist"):
        agent_kubeconfig(str(tmp_path / "missing"))
    with pytest.raises(AgentIdentityMissing):
        AgentKubeReader(None)  # never the default kubeconfig
    (tmp_path / "kc").write_text("x")
    assert agent_kubeconfig(str(tmp_path / "kc")) == str(tmp_path / "kc")


def test_kubectl_in_cluster_mode_cannot_read_home_kubeconfig(tmp_path):
    from deploy_impact.tools.kubectl import NO_HOME, run_kubectl

    probe = tmp_path / "probe.sh"
    probe.write_text('#!/bin/sh\necho "HOME=$HOME KC=${KUBECONFIG:-unset}"\n')
    probe.chmod(0o755)
    r = run_kubectl(["get", "pods"], None, 5, 1000, binary=str(probe))
    assert f"HOME={NO_HOME}" in r.output and "KC=unset" in r.output


def test_validator_lessons_from_the_first_real_runs():
    """Cases found by re-validating the first two kind investigations (docs/TESTING-REPORT.md)."""
    from datetime import UTC, datetime

    from deploy_impact.tools.evidence import Evidence
    from deploy_impact.tools.findings import _text_numbers

    # a range inherits the unit written after its second number
    assert _text_numbers("peaks of 135 to 143 MB", 10) == [(135.0, "mb"), (143.0, "mb")]
    ws = Evidence(id="ev_ws", run_id="r", scope=SCOPE, kind="promql_range", params={}, result_ref="x",
                  numbers=[135241728.0, 143020032.0, 103686144.0], links=[], created_at=datetime.now(UTC))  # fmt: skip
    sub = FindingsIn.model_validate({
        "summary": "s",
        "findings": [
            {"claim": "Working set peaks reach 135 to 143 MB.", "severity": "medium", "evidence_ids": ["ev_ws"],
             "numbers": [{"name": "peak", "value": 143020032.0, "unit": "bytes"}]},
            # brief facts back declared numbers too
            {"claim": "CPU per request is 6.4257 ms against a median of 0.8162 ms.", "severity": "high",
             "evidence_ids": ["ev_ws"], "numbers": [{"name": "value", "value": 6.4257, "unit": "ms"}]},
            # rounding 98.9 MiB to "about 100 MiB" is still refused
            {"claim": "RSS is about 100 MiB.", "severity": "low", "evidence_ids": ["ev_ws"], "numbers": []},
        ],
        "suspected_changes": [], "next_steps": [], "proposed_playbooks": [],
    })  # fmt: skip
    v = validate_findings(sub, {"ev_ws": ws}, [6.4257, 0.8162], [], 0.01, 10)
    assert [f.severity for f in v.findings] == ["medium", "high"]
    assert len(v.dropped) == 1 and "100" in v.dropped[0].reasons[0]
