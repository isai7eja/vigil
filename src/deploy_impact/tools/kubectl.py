"""Read-only `kubectl` for the agent (plan 2.16 layers 3 and 4) and output redaction.

Layer 1 is the agent ServiceAccount, which cannot write; this module is defence in depth: the command is
split with `shlex`, checked against an allowlist and run with an argument list (never a shell). Rejections
carry a clear message for the agent and are audited by the caller.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass

ALLOWED = {
    "get", "describe", "logs", "top", "events", "explain", "api-resources", "api-versions", "version",
}  # fmt: skip
ALLOWED_PAIRS = {("auth", "can-i"), ("rollout", "history"), ("rollout", "status")}
REJECTED_FLAGS = {"--kubeconfig", "--token", "--as", "--as-group", "--as-uid", "--server", "-s", "--context",
                  "--cluster", "--user", "--certificate-authority", "--client-key", "--client-certificate",
                  "--insecure-skip-tls-verify", "--username", "--password"}  # fmt: skip
FILE_FLAGS = {"-f", "--filename", "-k", "--kustomize"}
WATCH_FLAGS = {"-w", "--watch", "--watch-only", "--follow"}
SHELL_CHARS = re.compile(r"[|;&`<>$\\]|\$\(|\n")
SECRET_RESOURCES = re.compile(r"^(secrets?|secret/.*|secrets/.*)$", re.IGNORECASE)

_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:TOKEN|PASSWORD|PASSWD|SECRET|KEY|CREDENTIAL)[A-Za-z0-9_.-]*"
REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        "[REDACTED PRIVATE KEY]",
    ),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED JWT]"),
    # env listings and inline pairs: `NAME=value`, `NAME: value`, describe's `NAME:  value`
    (re.compile(rf"(?i)\b({_SECRET_NAME})(\s*[:=]\s*)(\"[^\"]*\"|\S+)"), r"\1\2[REDACTED]"),
    # pod spec JSON/YAML: {"name": "DB_PASSWORD", "value": "..."} and name:/value: pairs
    (re.compile(rf'(?i)("name"\s*:\s*"{_SECRET_NAME}"\s*,\s*"value"\s*:\s*")[^"]*(")'), r"\1[REDACTED]\2"),
    (re.compile(rf"(?im)(-\s*name:\s*{_SECRET_NAME}\s*\n\s*value:\s*)(.+)$"), r"\1[REDACTED]"),
]


class KubectlRejected(ValueError):
    """The command is not allowed; the message is shown to the agent."""


@dataclass
class KubectlResult:
    argv: list[str]
    exit_code: int
    output: str
    truncated: bool
    duration_s: float


def redact(text: str) -> str:
    """Mask secret-like values (env vars named *TOKEN*/*PASSWORD*/*SECRET*/*KEY*, bearer tokens, keys)."""
    for pat, repl in REDACTIONS:
        text = pat.sub(repl, text)
    return text


def check_args(command: str, namespace: str | None) -> list[str]:
    """Split and check a kubectl command (with or without the leading `kubectl`). Returns the argument list.

    The namespace is pinned to the run's scope: `-n/--namespace` must equal it (it is added when missing) and
    `-A/--all-namespaces` is refused. Cluster-scoped resources (nodes, PVs) are unaffected by `-n`.

    Raises:
        KubectlRejected: shell syntax, a verb outside the allowlist, a credential/context flag, `-f`/`-k`
            (the agent has no files; remote manifests are not fetched), `--raw` (bypasses the namespace pin),
            watch/follow (no streaming within the tool time limit), another namespace, or a secrets read.
    """
    if SHELL_CHARS.search(command):
        raise KubectlRejected("shell syntax (pipes, redirects, ;, &&, $(), backticks, $VAR) is not allowed")
    try:
        args = shlex.split(command)
    except ValueError as e:
        raise KubectlRejected(f"cannot parse command: {e}") from e
    if args and args[0] == "kubectl":
        args = args[1:]
    if not args:
        raise KubectlRejected("empty command")
    verb = args[0]
    pair = (args[0], args[1]) if len(args) > 1 else None
    if verb not in ALLOWED and pair not in ALLOWED_PAIRS:
        raise KubectlRejected(
            f"kubectl {' '.join(args[:2])} is not allowed; read-only verbs only: "
            f"{sorted(ALLOWED)} and {sorted(' '.join(p) for p in ALLOWED_PAIRS)}"
        )
    ns_given: list[str] = []
    for i, a in enumerate(args[1:], start=1):
        flag, _, inline = a.partition("=")
        if flag in REJECTED_FLAGS:
            raise KubectlRejected(f"flag {flag} is not allowed (the tool's identity is fixed)")
        if flag in FILE_FLAGS:
            raise KubectlRejected(
                f"flag {flag} is not allowed (no manifests or log follow; name resources directly)"
            )
        if flag in WATCH_FLAGS:
            raise KubectlRejected(f"{flag} streams output; not allowed")
        if flag == "--raw":
            raise KubectlRejected("--raw is not allowed")
        if flag in {"-A", "--all-namespaces"}:
            raise KubectlRejected(f"{flag} is not allowed; this run is scoped to namespace {namespace}")
        if flag in {"-n", "--namespace"}:
            ns_given.append(inline or (args[i + 1] if i + 1 < len(args) else ""))
        if (
            SECRET_RESOURCES.match(a)
            or a.lower().startswith(("secret/", "secrets/"))
            or (
                verb in {"get", "describe"}
                and i == 1
                and any(p.lower() in {"secret", "secrets"} for p in a.split(","))
            )
        ):
            raise KubectlRejected("reading secrets is not allowed")
    if any(n != namespace for n in ns_given):
        raise KubectlRejected(f"namespace must be {namespace} (found {ns_given})")
    if not ns_given and namespace:
        args.append(f"--namespace={namespace}")
    return args


def run_kubectl(
    args: list[str], kubeconfig: str | None, timeout_s: int, max_output_bytes: int, binary: str = "kubectl"
) -> KubectlResult:
    """Run an already-checked command with the agent identity; output is redacted and size-capped."""
    import time

    env = {k: v for k, v in os.environ.items() if not k.startswith("KUBE")}
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    t0 = time.monotonic()
    try:
        p = subprocess.run(  # noqa: S603  # argument list, checked by check_args; never a shell
            [binary, *args], capture_output=True, timeout=timeout_s, env=env, check=False
        )
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, code = (e.stdout or b"") + f"\n[timed out after {timeout_s}s]".encode(), 124
    text = out.decode(errors="replace")
    truncated = len(text.encode()) > max_output_bytes
    if truncated:
        text = text.encode()[:max_output_bytes].decode(errors="ignore") + "\n[output truncated]"
    return KubectlResult([binary, *args], code, redact(text), truncated, time.monotonic() - t0)
