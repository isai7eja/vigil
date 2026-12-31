"""Sandbox runner: every playbook / ad-hoc script runs in a fresh subprocess with limits.

Limits: wall time (default 60s, then SIGKILL), CPU seconds and address space (RLIMIT_CPU / RLIMIT_AS), file size
(RLIMIT_FSIZE), output size. Isolation: `python -I`, empty temp working dir, minimal environment (no shell
KUBECONFIG, no tokens except the SDK's read-only ones), and the audit-hook guard in `_bootstrap`. In
production the sandbox is its own Deployment with a read-only root filesystem and a NetworkPolicy; this
runner is the same code path.
"""

from __future__ import annotations

import contextlib
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MIB = 1024 * 1024
DEFAULT_PORTS = {"http": 80, "https": 443}
IN_CLUSTER_ENV = ("KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT")


@dataclass
class SandboxLimits:
    """Per-run resource limits (config: investigations.sandbox_*)."""

    wall_s: int = 60
    cpu_s: int = 60
    memory_mib: int = 1024
    file_mib: int = 16
    output_bytes: int = 65536


@dataclass
class SandboxEnv:
    """What the SDK may reach for one run (all read-only)."""

    namespace: str | None
    prometheus_url: str
    kubeconfig: str | None
    cluster_wide_prefixes: list[str]
    inspector_urls: dict[str, str] = field(default_factory=dict)
    github_repo: str | None = None
    github_api: str = "https://api.github.com"
    k8s_server: str | None = None

    def endpoints(self) -> list[tuple[str, int]]:
        """(host, port) pairs the SDK may connect to; nothing else is reachable from the script."""
        urls = [self.prometheus_url, self.github_api, *self.inspector_urls.values()]
        if self.k8s_server:
            urls.append(self.k8s_server)
        out = set()
        for u in urls:
            parts = urlsplit(u)
            if parts.hostname:
                out.add(
                    (parts.hostname, parts.port or DEFAULT_PORTS.get(parts.scheme, DEFAULT_PORTS["https"]))
                )
        return sorted(out)


@dataclass
class SandboxResult:
    """Outcome of one run; `violations` are the guard's refusals parsed from stderr."""

    exit_code: int
    result: Any
    stdout: str
    stderr: str
    killed: str | None
    duration_s: float
    violations: list[str]

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.killed is None and not self.violations


def _limits(lim: SandboxLimits) -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (lim.cpu_s, lim.cpu_s))
    resource.setrlimit(resource.RLIMIT_FSIZE, (lim.file_mib * MIB, lim.file_mib * MIB))
    with contextlib.suppress(
        ValueError, OSError
    ):  # macOS lacks RLIMIT_AS; the container limit applies in-cluster
        resource.setrlimit(resource.RLIMIT_AS, (lim.memory_mib * MIB, lim.memory_mib * MIB))


def run_script(code: str, inputs: dict[str, Any], env: SandboxEnv, limits: SandboxLimits) -> SandboxResult:
    """Run `code` once. Never raises for script failures; they are reported in the result."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="deploy-impact-sandbox-") as tmp:
        script = Path(tmp) / "script.py"
        script.write_text(code)
        result_path = Path(tmp) / "result.json"
        sdk = {
            "namespace": env.namespace,
            "prometheus_url": env.prometheus_url.rstrip("/"),
            "kubeconfig": os.path.abspath(env.kubeconfig)
            if env.kubeconfig
            else None,  # child cwd is the temp dir
            "cluster_wide_prefixes": env.cluster_wide_prefixes,
            "inspector_urls": env.inspector_urls,
            "github_repo": env.github_repo,
            "github_api": env.github_api,
            "endpoints": env.endpoints(),
            "tmp": tmp,
            "result_path": str(result_path),
            "inputs": inputs,
        }
        child_env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp, "LANG": "C.UTF-8",
                     "PYTHONDONTWRITEBYTECODE": "1", "MPLCONFIGDIR": tmp, "NO_PROXY": "*",
                     "DEPLOY_IMPACT_SDK": json.dumps(sdk)}  # fmt: skip
        child_env |= {k: os.environ[k] for k in IN_CLUSTER_ENV if k in os.environ}
        try:
            p = subprocess.run(  # noqa: S603  # fixed argv: our interpreter + bootstrap module + script path
                [sys.executable, "-I", "-m", "deploy_impact.sandbox._bootstrap", str(script)],
                cwd=tmp,
                env=child_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=limits.wall_s,
                preexec_fn=lambda: _limits(limits),  # noqa: PLW1509  # single-threaded caller
                check=False,
            )
            code_, out, err, killed = p.returncode, p.stdout, p.stderr, None
        except subprocess.TimeoutExpired as e:
            code_, out, err = -9, e.stdout or b"", e.stderr or b""
            killed = f"wall time limit {limits.wall_s}s exceeded"
        if code_ in (-24, -9) and killed is None:  # SIGXCPU / SIGKILL from RLIMIT_CPU
            killed = f"cpu limit {limits.cpu_s}s exceeded"
        result, bad_result = None, None
        if result_path.exists():
            try:
                result = json.loads(result_path.read_text())
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                bad_result = f"result.json is not valid JSON: {e}"
    stdout = out.decode(errors="replace")[: limits.output_bytes]
    stderr = err.decode(errors="replace")[-limits.output_bytes :]
    violations = [
        ln.split("SandboxViolation: ", 1)[1] for ln in stderr.splitlines() if "SandboxViolation: " in ln
    ]
    if bad_result:
        violations.append(bad_result)
    if len(json.dumps(result, default=str)) > limits.output_bytes:
        result, violations = None, [*violations, f"result larger than {limits.output_bytes} bytes; dropped"]
    return SandboxResult(code_, result, stdout, stderr, killed, time.monotonic() - t0, violations)


def k8s_server_of(kubeconfig: str | None) -> str | None:
    """API server URL from a kubeconfig (for the network allowlist); in-cluster: the service env vars."""
    if not kubeconfig:
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        return f"https://{host}:{port}" if host else None
    import yaml

    doc = yaml.safe_load(Path(kubeconfig).read_text())
    server: str = doc["clusters"][0]["cluster"]["server"]
    return server
