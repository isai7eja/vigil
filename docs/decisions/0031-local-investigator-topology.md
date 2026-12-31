# 0031. Local investigations: in-cluster queue, laptop worker with the agent identity

Status: accepted (made autonomously, 2026-12-31): **please review**

## Context
`ClaudeCliRunner` uses the developer's own Claude Code login, so it cannot run inside the kind pods. The plan
says it is "local laptop / kind" and never enabled in a shared deployment.

## Decision
- The in-cluster FlagDispatcher turns every accepted flag into a `queued` investigation job in Postgres. The
  in-cluster worker never claims investigations; they have their own queue (`Store.claim_investigation`).
- `deploy-impact --config config/tasks.local.yaml investigate` runs on the laptop. It uses port-forwarded
  Postgres and Prometheus, writes local artifacts and profiles (`artifacts/`), claims jobs and runs
  `claude -p` in an empty temp dir.
- The CLI flags are `--tools ""`, `--strict-mcp-config`, `--allowedTools mcp__deploy_impact__*`,
  `--setting-sources ""` (no user/project settings, so no developer or company hooks and no CLAUDE.md),
  `--no-session-persistence`, `--max-turns`, `--max-budget-usd`, and `--output-format stream-json --verbose`
  (full transcript, stored as `transcript-{run}.jsonl`). The process gets a minimal environment (PATH, HOME,
  USER, LANG, TMPDIR, SHELL), so no `KUBECONFIG` from the shell.
- The tool server is started by the CLI from `config/agent-mcp.json`, with `KUBECONFIG=dev/kubeconfig-agent`.
  That file is a TokenRequest token for `deploy-impact-agent` (`dev/agent-kubeconfig.sh`, 12h). Node inspectors
  are reached through port-forwards (`investigations.node_inspector_urls`).

## Consequences
In production the same queue is drained by an in-cluster worker with `harness.runner: agent_sdk` (decision 0034).
