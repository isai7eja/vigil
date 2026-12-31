"""AgentRunner: one interface, two runtimes, same prompt / MCP config / tools / contract.

- `ClaudeCliRunner`: local laptop / kind. `claude -p` in an empty temp directory with no built-in tools, only
  our MCP server, the developer's own login. Never enabled in a shared deployment.
- `AgentSdkRunner`: production (Claude Agent SDK, API key from a Secret). Until a key exists it refuses to run.

Both write the full transcript to `transcript.jsonl` and leave the findings in `submitted_findings.json`
(written by the tool server's `submit_findings`); the caller reads and validates them.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any, Protocol

from deploy_impact.config import Config, parse_duration

log = logging.getLogger(__name__)
ALLOWED_TOOLS = "mcp__deploy_impact__*"
MCP_SERVER = "deploy_impact"


@dataclass
class RunResult:
    """What one agent run produced: transcript, turns, cost and why it ended (`error` None = finished)."""

    transcript: str  # raw harness transcript (JSON lines); the caller stores it as an artifact
    turns: int
    cost_usd: float
    error: str | None
    runner: str
    model: str
    budget_exceeded: bool = False
    duration_s: float = 0.0
    cost_estimated: bool = False  # no final result (timeout/crash): cost charged at the per-run maximum


class AgentRunner(Protocol):
    """Runs the agent once on a brief with the tool server described by `run_file`."""

    name: str

    def unavailable(self) -> str | None:
        """Why this runner cannot run here (missing binary, key or SDK), or None when it can."""
        ...

    def run(self, brief: dict[str, Any], run_file: Path) -> RunResult: ...


def render_mcp_config(cfg: Config, template: Path, run_file: Path, config_path: str, out: Path) -> Path:
    """Per-run MCP config from `config/agent-mcp.json` (placeholders ${UV} ${PROJECT} ${CONFIG} ${RUN_FILE}
    ${AGENT_KUBECONFIG}). The tool server gets the agent kubeconfig, never the developer's."""
    project = Path.cwd().resolve()
    agent_kc = cfg.investigations.agent_kubeconfig
    text = Template(template.read_text()).substitute(
        UV=shutil.which("uv") or "uv",
        PROJECT=str(project),
        CONFIG=str((project / config_path).resolve()),
        RUN_FILE=str(run_file.resolve()),
        AGENT_KUBECONFIG=str((project / agent_kc).resolve()) if agent_kc else "",
    )
    out.write_text(text)
    out.chmod(0o600)
    return out


class ClaudeCliRunner:
    """`claude -p` with MCP tools only, stream-json transcript."""

    name = "claude_cli"

    def __init__(self, cfg: Config, config_path: str, binary: str = "claude"):
        self.cfg, self.config_path, self.binary = cfg, config_path, binary

    def unavailable(self) -> str | None:
        return None if shutil.which(self.binary) else f"`{self.binary}` CLI is not installed"

    def argv(self, mcp_config: Path, system_prompt: Path) -> list[str]:
        inv, h = self.cfg.investigations, self.cfg.harness
        return [
            self.binary, "-p",
            "--model", h.model,
            "--tools", "",
            "--strict-mcp-config", "--mcp-config", str(mcp_config),
            "--allowedTools", ALLOWED_TOOLS,
            "--system-prompt-file", str(system_prompt),
            "--max-turns", str(inv.max_turns),
            "--max-budget-usd", f"{inv.max_budget_usd_per_run:.2f}",
            "--setting-sources", "",
            "--no-session-persistence",
            "--output-format", "stream-json", "--verbose",
        ]  # fmt: skip

    def run(self, brief: dict[str, Any], run_file: Path) -> RunResult:
        h, inv = self.cfg.harness, self.cfg.investigations
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="deploy-impact-agent-") as tmp:
            mcp = render_mcp_config(
                self.cfg, Path(h.mcp_config), run_file, self.config_path, Path(tmp) / "mcp.json"
            )
            argv = self.argv(mcp, Path(h.system_prompt).resolve())
            # Empty working directory and a minimal environment: no CLAUDE.md, no project settings, no kubeconfig.
            env = {
                k: v
                for k, v in os.environ.items()
                if k in {"PATH", "HOME", "USER", "LANG", "TMPDIR", "SHELL"}
            }
            env["NO_PROXY"] = "*"
            work = Path(tmp) / "work"
            work.mkdir()
            try:
                p = subprocess.run(  # noqa: S603  # fixed argv, no shell
                    argv,
                    input=json.dumps(brief, indent=1),
                    capture_output=True,
                    text=True,
                    cwd=work,
                    env=env,
                    timeout=parse_duration(inv.timeout),
                    check=False,
                )
                out, err, code = p.stdout, p.stderr, p.returncode
            except subprocess.TimeoutExpired as e:
                out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
                err, code = f"timed out after {inv.timeout}", -1
        return self._result(out, err, code, time.monotonic() - t0)

    def _result(self, out: str, err: str, code: int, dur: float) -> RunResult:
        final: dict[str, Any] = {}
        mcp_status: str | None = None
        for line in out.splitlines():
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "result":
                final = msg
            elif msg.get("type") == "system" and msg.get("subtype") == "init":
                servers = {s.get("name"): s.get("status") for s in msg.get("mcp_servers") or []}
                mcp_status = servers.get(MCP_SERVER, "missing")
        subtype = str(final.get("subtype", ""))
        budget = "budget" in subtype
        error = None
        if mcp_status is not None and mcp_status != "connected":
            # Without the tool server the agent can only answer from the brief; that is a harness failure.
            error = f"MCP tool server {MCP_SERVER} {mcp_status}"
        elif code != 0 or final.get("is_error") or not final:
            error = f"claude exit {code} {subtype}: {(final.get('result') or err or '')[:500]}".strip()
        # Without a final message the real cost is unknown; charge the run maximum so the daily budget holds.
        cost = float(final["total_cost_usd"]) if "total_cost_usd" in final else None
        return RunResult(
            transcript=out,
            turns=int(final.get("num_turns") or 0),
            cost_usd=cost if cost is not None else self.cfg.investigations.max_budget_usd_per_run,
            cost_estimated=cost is None,
            error=error,
            runner=self.name,
            model=self.cfg.harness.model,
            budget_exceeded=budget,
            duration_s=dur,
        )


class AgentSdkRunner:
    """Production runner (Claude Agent SDK). Same MCP config, prompt, allowed tools, max turns and budget.

    Not runnable until `ANTHROPIC_API_KEY` is provided through a Secret and the SDK is installed (until
    then it is exercised only against the stub tool server); refuses with a clear error instead of guessing.
    """

    name = "agent_sdk"

    def __init__(self, cfg: Config, config_path: str):
        self.cfg, self.config_path = cfg, config_path

    def unavailable(self) -> str | None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return "agent_sdk runner needs ANTHROPIC_API_KEY from a Secret (not configured)"
        return "agent_sdk runner is not wired yet: production key and claude-agent-sdk pending"

    def run(self, brief: dict[str, Any], run_file: Path) -> RunResult:
        reason = self.unavailable() or "agent_sdk runner failed"
        return RunResult("", 0, 0.0, reason, self.name, self.cfg.harness.model)


def make_runner(cfg: Config, config_path: str) -> AgentRunner:
    """The runner named by `harness.runner` (claude_cli locally, agent_sdk in production)."""
    return (
        ClaudeCliRunner(cfg, config_path)
        if cfg.harness.runner == "claude_cli"
        else AgentSdkRunner(cfg, config_path)
    )
