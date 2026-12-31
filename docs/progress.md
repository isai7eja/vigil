# Progress

Plan: `plan.md` (Revision 3.1). Decisions made while working alone: `docs/decisions/` and
`docs/DECISIONS-FOR-REVIEW.md` (summary for the human).

## Done

| Phase / slice | Status | Evidence |
|---|---|---|
| 1 Prerequisites | done | kind 0.33.0, kubectl 1.37, helm 4.3, argocd 3.6.7 (in `dev/bin`), Python 3.12.15 (uv), uv 0.13.1, git 2.54, gh 2.101, Claude Code 2.1.352, Docker 29.8 (colima VM 4 CPU / 6 GiB, shared). D9 → podinfo (Docker VM has ~4.5 GiB free, < 12 GB) |
| 2 Repo + safety | done | guard hook unit-tested (blocks minikube/`~/.kube`/non-kind contexts; allows `KUBECONFIG=./dev/kubeconfig-kind`); deny rules; ruff + pytest hooks; `promql-reviewer` |
| 3 Local env | done (1 worker, see decision 0003) | kind `deploy-impact`; kube-prometheus-stack; ingress-nginx + metrics; Argo CD + notifications; GitOps = GitHub `isai7eja/vigil` branch `gitops`; podinfo v1.0.0/v1.0.1/v2.0.0(leak)/v2.1.0(cpu)/v3.0.0; k6 load ~7 rps; Postgres |
| 4 Explore | partial | `docs/findings.md`; fixtures `noop_v100_v101`, `leak_v101_v200`; 24h noise baseline **not yet run** |
| 5 Design | done for Rev 2 | `docs/DESIGN.md` (Rev 3 sections being added) |
| 6.1 Analyzer + CLI | done | `deploy-impact check`; real cluster: no-op → no_significant_change, leak → regression |
| 6.2 Job store/scheduler/worker | done | leases + SKIP LOCKED + partial unique index; tests for crash/restart and concurrent claim |
| 6.3 Intake | done | Argo webhook (real notifications), CI POST, poller; one job per commit |
| 6.4 Supersede/rollback | done | live: rollback marked `rolled_back` with results kept |
| 6.5 Event collector | done | events + pod OOMKilled terminations, resourceVersion resume |
| 6.6 Periodic checks | done | unit-tested; live report pending |
| 6.7 Code refs | done | GitHub compare against `isai7eja/vigil@demo-src` (live) |
| 6.8 Narration | done | template, claude_code, api stub, fallback, traceability test |
| 6.9 Publishers | done | stdout, file (Slack moved to 8.9) |
| 6.10 Right-sizing | done (Rev 2 form) | final checkpoint + weekly report |
| 7.0 Rev 3 layout | done | domain packages under `src/deploy_impact/`, `mypy --strict` clean, code-reviewer + promql-reviewer per slice |
| 7.1 Scope everywhere | done | `Scope` model; `jobs.app`, `events.cluster` (migration 0002); every domain store method takes a scope (tested) |
| 7.2 Artifact store | done | filesystem store on PVC `deploy-impact-artifacts`; retention cleanup in housekeeping |
| 7.3 Recording + alert rules | done | `deploy/rules/` shipped via GitOps; promtool clean; `verify-rules` 0.0–0.009% vs raw (44 rows, live) |
| 7.4 Continuous scan | done | seasonal median/MAD, 3 consecutive scans, DB slots (replicas dedupe); live leak flagged (Phase 9 run) |
| 7.5 Flag dispatcher + /alerts | done | fingerprint, atomic claim, cooldown, hourly cap; 8 concurrent dispatchers on Postgres → 1 accepted |
| 7.6 Versions / last stable / batch | done | version timeline, last-stable comparison (comparability rule 0028), batch_review job type (migration 0003) |
| 7.7 Rolling right-sizing | done | rolling window with confidence + reset-by-deploy |
| 7.8 Annotations | done | `deploy-impact/*` overrides incl. exclude, checkpoints, min-requests, investigations |
| 7.9 EventSource | done | Collector vs Kfuse (recorded fixture), chosen by discovery |
| 7.10 Discovery | done | environment + app profiles (live: retention, scrape intervals, ingress hosts, no volume stats on kind) |
| 8.1 MCP tool server | done | 19 tools, evidence records, scope-checked PromQL lexer, range caps; live against kind; MCP list/call tested |
| 8.2 Read-only access | done | agent SA + ClusterRole; `can-i --list` read verbs only; direct writes/exec/secrets/nodes-proxy/token refused by API server (live); self-check fails on a temporary write grant (live); inspector DaemonSet, read-only mounts (spec test) |
| 8.3 Sandbox + SDK | done | rlimits + audit-hook guard; forbidden host/write/delete/process/ctypes/CPU loop refused (tests + live); SDK patch with agent token → 403 (live) |
| 8.4 Playbooks | done (repo stand-in) | `playbooks/` with 5 seeds + tests; resolution app → cluster → global; proposals saved for review, no PR (0035) |
| 8.5 AgentRunner | done | `ClaudeCliRunner` (MCP-only flags verified with the real CLI); `AgentSdkRunner` refuses until a key exists |
| 8.6 Dispatcher → jobs | done | queue, concurrency, daily budget, self-check gate, retries (tests) |
| 8.7 Evidence validator | done | fabricated number + unbacked claim dropped (test); unit-aware matching (0030) |
| 8.8 Prompt | done | `config/prompts/investigator.md` v2 (metric rules, recorded-series labels, citability), version recorded per run |
| 8.9 Slack (files) | done | Block Kit JSON → `slack_message.json` + markdown; no Slack API calls (0026) |
| 8.10 Two-way Slack | done | signed `/slack/events`; thread reply → follow-up in the same thread; reactions → per-user votes per fingerprint in later briefs; dev simulator, no real Slack (0038) |
| Agent identity in-cluster | done | `deploy-impact-investigator` as SA `deploy-impact-agent`, self-check, NetworkPolicy; live 403s (0034 option B) |
| Daily digest | done | `daily-digest` report: info signals per app/family/signal + investigations summary with cost; run live in-cluster |
| Explainer docs | done | `README.md`, `docs/EXPLAINING-IT.md`, `docs/ARCHITECTURE.md`, `docs/FAILURE-MODES.md`, branch READMEs |
| 8 hardening | done | all code-reviewer (16) and PromQL-reviewer (7) MUSTs fixed with regression tests; sandbox re-verified live (0037) |
| Trigger funnel | done | severity, memory forecast alert, opt-in team alerts, timelines, `send_resolved`, rollout hold (0036); live on kind |
| 9 Scenarios | partial | leak → OOM alert + scan dedupe → 2 real investigations found the flag cause; team alert fire/resolve; deploy train → one batch review. See `docs/TESTING-REPORT.md` |

## Next

APPROVAL GATE 3: review `docs/DECISIONS-FOR-REVIEW.md` and `docs/TESTING-REPORT.md`. Then: silences / SLO burn / HPA /
node pressure triggers; a real Slack poster; option C of 0034 if the security review prefers it; the 24h noise baseline.

## Open problems

- 24h noise baseline not run (cluster has existed for ~1.5h).
- Feature flags: podinfo ≥ 3.1.0 reads ConfigMap `podinfo-flags` (`dev/flags.sh leak|cpu on|off`), no deploy needed.
- No agent runtime in the cluster (no API key, no `claude` CLI in the image), so in-cluster investigations stay queued;
  run them from the laptop investigator.
- The agent kubeconfig (`dev/agent-kubeconfig.sh 2h`) is short-lived; re-create it before a local investigator run.
