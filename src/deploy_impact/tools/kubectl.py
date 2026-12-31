"""Read-only `kubectl` for the agent and output redaction.

Layer 1 is the agent ServiceAccount, which cannot write; this module is defence in depth: the command is
split with `shlex`, checked against an allowlist and run with an argument list (never a shell). Rejections
carry a clear message for the agent and are audited by the caller.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from typing import Any

ALLOWED = {
    "get", "describe", "logs", "top", "events", "explain", "api-resources", "api-versions", "version",
}  # fmt: skip
ALLOWED_PAIRS = {("auth", "can-i"), ("rollout", "history"), ("rollout", "status")}
# Flag allowlist. Every token starting with "-" must be one of these, written as
# `--flag`, `--flag=value`, `--flag value` or `-x value`; bundled (`-Ao`) or attached (`-nX`) short flags are
# refused, so pflag shorthand cannot smuggle a second namespace, -A or -f past the check.
VALUE_FLAGS = {
    "-o",
    "--output",
    "-l",
    "--selector",
    "--field-selector",
    "-n",
    "--namespace",
    "--tail",
    "--since",
    "--since-time",
    "-c",
    "--container",
    "--sort-by",
    "-L",
    "--label-columns",
    "--revision",
    "--limit-bytes",
    "--api-group",
    "--verbs",
    "--template",
    "--subresource",
    "--max-log-requests",
}
BOOL_FLAGS = {"--previous", "-p", "--timestamps", "--show-labels", "--no-headers", "--containers",
              "--all-containers", "--list", "--show-kind", "--namespaced", "--prefix", "--recursive",
              "--ignore-not-found", "--sum", "--show-managed-fields"}  # fmt: skip
NAMESPACE_FLAGS = {"-n", "--namespace"}
SHELL_CHARS = re.compile(r"[|;&`<>$\\]|\$\(|\n")
SECRET_KINDS = {"secret", "secrets"}

_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:TOKEN|PASSWORD|PASSWD|SECRET|KEY|CREDENTIAL)[A-Za-z0-9_.-]*"
_SECRET_KEY = re.compile(rf"(?i){_SECRET_NAME}")
REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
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
    """One kubectl execution: argv, exit code, redacted and size-capped output."""

    argv: list[str]
    exit_code: int
    output: str
    truncated: bool
    duration_s: float


def redact_obj(obj: Any) -> Any:
    """`redact` over every string in a JSON-like value; values under secret-like keys are masked whole."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: "[REDACTED]" if isinstance(k, str) and _SECRET_KEY.fullmatch(k) and isinstance(v, str)
                else redact_obj(v) for k, v in obj.items()}  # fmt: skip
    if isinstance(obj, list | tuple):
        return [redact_obj(v) for v in obj]
    return obj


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
    positionals: list[str] = []
    rest = iter(enumerate(args[1:], start=1))
    for _i, a in rest:
        if not a.startswith("-") or a == "-":
            positionals.append(a)
            continue
        flag, eq, inline = a.partition("=")
        if flag in BOOL_FLAGS and not eq:
            continue
        if flag not in VALUE_FLAGS or (not flag.startswith("--") and eq):
            raise KubectlRejected(
                f"flag {a} is not allowed; allowed: {sorted(VALUE_FLAGS | BOOL_FLAGS)} "
                "(write short flags separately, e.g. -o wide)"
            )
        value = inline if eq else next(rest, (0, ""))[1]
        if flag in NAMESPACE_FLAGS:
            ns_given.append(value)
    for a in positionals if verb in ALLOWED else positionals[1:]:
        for part in re.split(r"[,/]", a):
            if part.lower().split(".", 1)[0] in SECRET_KINDS:
                raise KubectlRejected("reading secrets is not allowed")
    if any(n != namespace for n in ns_given):
        raise KubectlRejected(f"namespace must be {namespace} (found {ns_given})")
    if not ns_given and namespace:
        args.append(f"--namespace={namespace}")
    return args


NO_HOME = "/nonexistent"


def run_kubectl(
    args: list[str], kubeconfig: str | None, timeout_s: int, max_output_bytes: int, binary: str = "kubectl"
) -> KubectlResult:
    """Run an already-checked command with the agent identity; output is redacted and size-capped.

    `kubeconfig` None means the in-cluster ServiceAccount: HOME is pointed away so ~/.kube/config (often an
    admin identity) can never be picked up.
    """
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("KUBE") or k.startswith("KUBERNETES_SERVICE")
    }
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    else:
        env["HOME"] = NO_HOME
    t0 = time.monotonic()
    try:
        p = subprocess.run(  # noqa: S603  # argument list, checked by check_args; never a shell
            [binary, *args], capture_output=True, timeout=timeout_s, env=env, check=False
        )
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        out, code = (e.stdout or b"") + f"\n[timed out after {timeout_s}s]".encode(), 124
    except FileNotFoundError:
        out, code = f"{binary} is not installed in this environment".encode(), 127
    text = redact(out.decode(errors="replace"))  # before truncation: a cut key must not escape redaction
    truncated = len(text.encode()) > max_output_bytes
    if truncated:
        text = text.encode()[:max_output_bytes].decode(errors="ignore") + "\n[output truncated]"
    return KubectlResult([binary, *args], code, text, truncated, time.monotonic() - t0)
