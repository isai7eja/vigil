"""Phase 8.2: node inspector (fixed commands over read-only host files), its pod spec, the agent RBAC and the
startup self-check."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from deploy_impact.inspector.reader import HostReader, InspectError
from deploy_impact.tools.selfcheck import FORBIDDEN_RESOURCES, rule_violations
from deploy_impact.tools.toolbox import ToolError

from .conftest import ROOT
from .test_tools import SCOPE, box  # noqa: F401  # fixture reuse

POD_UID = "0b5c6f8e-1234-4abc-9def-0123456789ab"


@pytest.fixture
def host(tmp_path) -> Path:
    h = tmp_path / "host"
    (h / "proc/1").mkdir(parents=True)
    (h / "proc/1/mounts").write_text(
        "overlay / overlay rw 0 0\nproc /proc proc rw 0 0\n/dev/vda1 /var ext4 rw 0 0\n"
    )
    (h / "proc/meminfo").write_text(
        "MemTotal:       8000000 kB\nMemAvailable:   2000000 kB\nHugePages_Total: 0\n"
    )
    (h / "proc/loadavg").write_text("1.50 0.75 0.25 3/412 9999\n")
    (h / "proc/uptime").write_text("12345.67 23456.78\n")
    (h / "proc/cpuinfo").write_text(
        "processor\t: 0\nmodel name\t: Fake CPU\nprocessor\t: 1\nmodel name\t: Fake CPU\n"
    )
    (h / "proc/pressure").mkdir()
    (h / "proc/pressure/memory").write_text(
        "some avg10=12.50 avg60=3.00 avg300=1.00 total=100\nfull avg10=5.00 avg60=1.00 avg300=0.50 total=50\n"
    )
    (h / "proc/net").mkdir()
    (h / "proc/net/dev").write_text(
        "Inter-|   Receive\n face |bytes packets errs drop fifo frame compressed multicast|bytes\n"
        "  eth0: 1000 10 1 2 0 0 0 0 2000 20 3 4 0 0 0 0\n"
    )
    for pid, comm, rss, ticks in [("42", "podinfo", 300000, 900), ("7", "kubelet", 90000, 5000)]:
        (h / "proc" / pid).mkdir()
        (h / "proc" / pid / "stat").write_text(
            f"{pid} ({comm}) S 1 1 1 0 -1 0 0 0 0 0 {ticks} 0 0 0 20 0 1 0\n"
        )
        (h / "proc" / pid / "status").write_text(f"Name:\t{comm}\nVmRSS:\t{rss} kB\n")
        (h / "proc" / pid / "cmdline").write_text(f"/bin/{comm}\x00--flag\x00")
        (h / "proc" / pid / "limits").write_text("Max open files 1024 1024 files\n")
    cg = (
        h
        / "sys/fs/cgroup/kubepods.slice/kubepods-burstable.slice"
        / f"kubepods-burstable-pod{POD_UID.replace('-', '_')}.slice"
    )
    cg.mkdir(parents=True)
    (cg / "memory.current").write_text("314572800\n")
    (cg / "memory.max").write_text("536870912\n")
    (cg / "memory.events").write_text("low 0\nhigh 0\nmax 12\noom 3\noom_kill 3\n")
    (cg / "memory.pressure").write_text("some avg10=40.00 avg60=10.00 avg300=2.00 total=999\n")
    (h / "etc").mkdir()
    (h / "etc/os-release").write_text('NAME="Debian GNU/Linux"\nVERSION_ID="12"\n')
    (h / "var/log").mkdir(parents=True)
    return h


def test_fixed_commands_read_host_files(host):
    r = HostReader(host)
    assert r.meminfo()["MemAvailable_bytes"] == 2000000 * 1024
    assert r.loadavg() == {"load1": 1.5, "load5": 0.75, "load15": 0.25, "running": 3, "tasks": 412}
    assert r.cpuinfo() == {"cpus": 2, "model": "Fake CPU"}
    assert r.pressure()["memory"]["some"]["avg10"] == 12.5
    top = r.processes(top=1, by="rss")
    assert top["top"][0]["comm"] == "podinfo" and top["top"][0]["rss_bytes"] == 300000 * 1024
    assert r.processes(by="cpu")["top"][0]["comm"] == "kubelet"
    assert r.process("42")["cmdline"] == "/bin/podinfo --flag"
    cg = r.cgroup(POD_UID)
    assert cg["memory.current"] == "314572800" and cg["memory.events"]["oom_kill"] == 3
    assert r.net_stats()["interfaces"]["eth0"]["rx_drop"] == 2
    assert r.os_release()["VERSION_ID"] == "12"
    assert [m["mount"] for m in r.df()["mounts"]] == ["/", "/var"]
    assert r.kernel_log()["file"] is None  # kind nodes log to journald only


def test_inspector_rejects_free_form_input(host):
    r = HostReader(host)
    for cmd, args in [
        ("sh", {}),
        ("cat", {"path": "/etc/shadow"}),
        ("process", {"pid": "../../etc"}),
        ("cgroup", {"pod_uid": "../../../etc"}),
        ("processes", {"top": "5; rm -rf /"}),
        ("meminfo", {"path": "x"}),
    ]:
        with pytest.raises(InspectError):
            r.run(cmd, args)


def _docs(name: str) -> list[dict]:
    return [
        d for d in yaml.safe_load_all((ROOT / "dev/gitops-template/deploy-impact" / name).read_text()) if d
    ]


def test_inspector_pod_spec_has_no_writable_host_access():
    ds = next(d for d in _docs("node-inspector.yaml") if d["kind"] == "DaemonSet")
    spec = ds["spec"]["template"]["spec"]
    assert not spec.get("hostPID") and not spec.get("hostNetwork") and not spec.get("hostIPC")
    assert spec["automountServiceAccountToken"] is False
    host_vols = {v["name"]: v["hostPath"]["path"] for v in spec["volumes"] if "hostPath" in v}
    assert not any("sock" in p or "containerd" in p or "kubelet" in p for p in host_vols.values())
    for c in spec["containers"]:
        sc = c["securityContext"]
        assert sc["privileged"] is False and sc["allowPrivilegeEscalation"] is False
        assert sc["readOnlyRootFilesystem"] is True and sc["capabilities"]["drop"] == ["ALL"]
        mounts = {m["name"]: m for m in c["volumeMounts"]}
        for name in host_vols:
            assert mounts[name]["readOnly"] is True, name


def test_agent_clusterrole_grants_read_verbs_only():
    role = next(d for d in _docs("agent-rbac.yaml") if d["kind"] == "ClusterRole")
    rules = [{"verbs": r["verbs"], "resources": r["resources"]} for r in role["rules"]]
    assert rule_violations(rules) == []
    granted = {res for r in rules for res in r["resources"]}
    assert not granted & (FORBIDDEN_RESOURCES | {"*"})


def test_selfcheck_flags_write_verbs_secrets_and_exec():
    assert rule_violations([{"verbs": ["create"], "resources": ["selfsubjectaccessreviews"]}]) == []
    bad = rule_violations(
        [
            {"verbs": ["get", "patch"], "resources": ["deployments"]},
            {"verbs": ["get"], "resources": ["secrets"]},
            {"verbs": ["create"], "resources": ["pods/exec"]},
            {"verbs": ["*"], "resources": ["*"]},
        ]
    )
    assert len(bad) >= 4 and any("patch" in b for b in bad) and any("secrets" in b for b in bad)


@pytest.mark.parametrize("pattern", ["pods/*", "*/exec", "*/*", "serviceaccounts/*", "secret*"])
def test_selfcheck_catches_wildcard_subresources(pattern):
    assert rule_violations([{"verbs": ["get"], "resources": [pattern]}]), pattern


def test_selfcheck_fails_on_incomplete_rules_review(monkeypatch):
    from types import SimpleNamespace

    from deploy_impact.tools import selfcheck

    status = SimpleNamespace(resource_rules=[], incomplete=True, evaluation_error="webhook authorizer")

    class Authz:
        def create_self_subject_rules_review(self, body):
            return SimpleNamespace(status=status)

        def create_self_subject_access_review(self, body):
            return SimpleNamespace(status=SimpleNamespace(allowed=False))

    monkeypatch.setattr(selfcheck.client, "AuthorizationV1Api", lambda api: Authz())
    r = selfcheck.run_selfcheck(None, ["demo"])
    assert not r.ok and any("incomplete" in v for v in r.violations)


class FakeInspector:
    def __init__(self):
        self.calls = []

    def inspect(self, node, command, args):
        self.calls.append((node, command, args))
        return {"node": node, "command": command, "result": {"memory": {"some": {"avg10": 12.5}}}}


def test_node_inspect_tool_is_limited_to_the_apps_nodes(box):  # noqa: F811  # pytest fixture
    box.ctx.inspector = FakeInspector()
    box.ctx.kube.pod_status = lambda ns, dep: [{"pod": "podinfo-abc", "node": "worker-1"}]
    r = box.node_inspect("worker-1", "pressure")
    assert r["evidence_id"].startswith("ev_") and r["result"]["memory"]["some"]["avg10"] == 12.5
    with pytest.raises(ToolError, match="runs no pod"):
        box.node_inspect("control-plane", "processes", top=5)
    assert box.ctx.inspector.calls == [("worker-1", "pressure", {})]
    kinds = [a.rsplit("_", 1)[-1] for a in box.ctx.artifacts.list(SCOPE, "investigations", "inv-1/audit")]
    assert kinds == ["inspect.json", "rejected.json"]


def test_node_inspect_cgroup_only_for_the_apps_pods(box):  # noqa: F811  # pytest fixture
    box.ctx.inspector = FakeInspector()
    mine = "11111111-2222-3333-4444-555555555555"
    box.ctx.kube.pod_status = lambda ns, dep: [{"pod": "podinfo-abc", "node": "worker-1", "uid": mine}]
    box.node_inspect("worker-1", "cgroup", pod_uid=mine)
    with pytest.raises(ToolError, match="is not a pod of"):
        box.node_inspect("worker-1", "cgroup", pod_uid="99999999-2222-3333-4444-555555555555")
    assert len(box.ctx.inspector.calls) == 1


def test_log_tail_reads_only_the_end_of_large_files(tmp_path, monkeypatch):
    from deploy_impact.inspector import reader

    monkeypatch.setattr(reader, "TAIL_SCAN_BYTES", 64)
    log = tmp_path / "var/log"
    log.mkdir(parents=True)
    (log / "kubelet.log").write_text("".join(f"line {i:04d}\n" for i in range(1000)))
    out = reader.HostReader(tmp_path).kubelet_log(lines=3)
    assert out["lines"] == ["line 0997", "line 0998", "line 0999"]
    assert all(
        ln.startswith("line ") and len(ln) == 9
        for ln in reader.HostReader(tmp_path).kubelet_log(lines=50)["lines"]
    )
