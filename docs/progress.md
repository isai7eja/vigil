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

## Next

Revision 3: module layout (Section 5), mypy strict, code-reviewer subagent → Phase 7 slices → Phase 8.

## Open problems

- 24h noise baseline not run (cluster has existed for ~1.5h).
- `dev/flags.sh` not applicable to podinfo (no flag service); feature-flag scenarios simulated with env toggles.
