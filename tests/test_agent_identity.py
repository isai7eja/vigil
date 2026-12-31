"""Production agent identity: the investigator pod runs as the read-only agent ServiceAccount with a short-lived
projected token, verifies itself at start, and claims nothing while its runner cannot run."""

from __future__ import annotations

import json

import pytest

from deploy_impact import cli
from deploy_impact.tools import kube
from deploy_impact.tools.selfcheck import SelfCheckResult

from .test_inspector import _docs


def test_investigator_pod_runs_as_agent_with_short_lived_projected_token():
    (dep,) = [d for d in _docs("investigator.yaml") if d["kind"] == "Deployment"]
    pod = dep["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "deploy-impact-agent"
    assert pod["automountServiceAccountToken"] is False
    token = next(v for v in pod["volumes"] if v["name"] == "agent-token")
    sat = next(s["serviceAccountToken"] for s in token["projected"]["sources"] if "serviceAccountToken" in s)
    assert sat["expirationSeconds"] <= 3600
    assert not any("secret" in v for v in pod["volumes"])  # no long-lived token Secret
    (c,) = pod["containers"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert "investigate" in c["args"]
    # the service's own pods never run as the agent, and the agent SA does not automount anywhere else
    for d in _docs("app.yaml"):
        if d["kind"] == "Deployment":
            assert d["spec"]["template"]["spec"]["serviceAccountName"] == "deploy-impact"
    (sa,) = [d for d in _docs("agent-rbac.yaml") if d["kind"] == "ServiceAccount"]
    assert sa["automountServiceAccountToken"] is False


@pytest.fixture
def in_cluster(tmp_path, monkeypatch, cfg):
    token = tmp_path / "token"
    token.write_text("t")
    monkeypatch.setattr(kube, "SA_TOKEN", str(token))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.delenv("DEPLOY_IMPACT_AGENT_KUBECONFIG", raising=False)
    monkeypatch.setattr(kube, "agent_api_client", lambda kc: object())
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    cfg.artifacts.profiles_root = str(tmp_path / "profiles")
    cfg.investigations.agent_kubeconfig = None
    return monkeypatch


def _selfcheck(monkeypatch, ok):
    from deploy_impact.tools import selfcheck

    res = SelfCheckResult(ok=ok, violations=[] if ok else ["cluster: allowed to patch deployments"])
    monkeypatch.setattr(selfcheck, "run_selfcheck", lambda api, ns: res)


def test_selfcheck_mode_uses_the_pods_identity_and_exit_code(in_cluster, capsys):
    _selfcheck(in_cluster, ok=True)
    assert cli.main(["--config", "x", "investigate", "--selfcheck"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["identity"] == "in-cluster ServiceAccount" and out["selfcheck"]["ok"] is True
    _selfcheck(in_cluster, ok=False)
    assert cli.main(["--config", "x", "investigate", "--selfcheck"]) == 1


def test_worker_claims_nothing_while_the_runner_cannot_run(in_cluster, monkeypatch, cfg, store):
    _selfcheck(in_cluster, ok=True)
    monkeypatch.setenv("DATABASE_URL", store.engine.url.render_as_string(hide_password=False))
    cfg.harness.runner = "agent_sdk"
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from datetime import UTC, datetime

    from deploy_impact.harness.investigate import enqueue

    from .test_investigations import _flag

    job = enqueue(store, _flag(), None, datetime.now(UTC))
    assert cli.main(["--config", "x", "investigate", "--once"]) == 3
    assert store.get(job.id).state == "queued" and store.get(job.id).attempts == 0


def test_no_identity_at_all_refuses_to_start(monkeypatch, cfg):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.delenv("DEPLOY_IMPACT_AGENT_KUBECONFIG", raising=False)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    cfg.investigations.agent_kubeconfig = None
    assert cli.main(["--config", "x", "investigate", "--selfcheck"]) == 2


def test_kubectl_missing_from_the_image_is_a_result_not_a_crash():
    from deploy_impact.tools.kubectl import run_kubectl

    r = run_kubectl(["get", "pods"], None, 5, 1000, binary="/nonexistent/kubectl")
    assert r.exit_code == 127 and "not installed" in r.output


def test_investigator_network_policy_admits_nothing_and_limits_egress():
    (np,) = [d for d in _docs("investigator.yaml") if d["kind"] == "NetworkPolicy"]
    assert np["spec"]["ingress"] == [] and set(np["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    ports = {p["port"] for rule in np["spec"]["egress"] for p in rule.get("ports", [])}
    assert ports == {53, 5432, 9102, 9090, 443, 6443}  # no 8080: the service's own API is unreachable
    (insp,) = [d for d in _docs("node-inspector.yaml") if d["kind"] == "NetworkPolicy"]
    allowed = [f["podSelector"]["matchLabels"]["app"] for f in insp["spec"]["ingress"][0]["from"]]
    assert "deploy-impact-investigator" in allowed
