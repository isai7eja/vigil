# Decisions for your review

I worked through `plan.md` (Rev 3.1) on my own and recorded every decision I made in `docs/decisions/` (0001–0038).
This page is the short version: **review the first table**. The second table is for reference.

How it was tested: `docs/TESTING-REPORT.md`. Status per phase: `docs/progress.md`.
All code is on branch `feature/autonomous-run`, pushed to `isai7eja/vigil`. Nothing is merged to `main`.

## Please review (these change behaviour or assume something about your environment)

| # | Decision | Why it needs you |
|---|---|---|
| 0001 | Demo app = podinfo 6.9.2 wrapped in our own images with built-in faults (leak, CPU burn, runtime flags from v3.1.0) | You may prefer a different demo service. |
| 0002 | GitHub `isai7eja/vigil`: `main` code, `gitops` for Argo CD, `demo-src` for compare/PR lookups; Gitea removed | Branch layout in a public repo. |
| 0005 | Candidate window starts 2 min after rollout; memory *decreases* are neutral for windows under 6h | Young pods hold less memory, so a drop right after a deploy is not real. The trade-off: real early improvements are not reported. |
| 0007 | 15m checkpoint publishes only if the change is > 2× threshold; `insufficient_data` only at the final checkpoint | Controls how noisy early reports are. |
| 0012 | Ingress traffic is mapped to a Deployment by assuming backend Service name == Deployment name | Breaks for apps whose Service is named differently. |
| 0013 | App = Deployment name everywhere (scopes, fingerprints, artifacts); the Argo app is stored separately | Your org may think in Argo apps or teams instead. |
| 0016 | The Kfuse events API shape is **assumed** (hand-written fixture) | Must be checked against a real Kfuse before `events.source: kfuse`. The default `auto` uses our collector. |
| 0017 | Continuous scan is a timer loop with DB slots (one replica scans per interval), not job rows | Different from the plan's job model. |
| 0020 | All work on `feature/autonomous-run`; merging is yours | Merge when happy. |
| 0028 | vs-last-stable only changes a verdict if the last stable version ran at least as long as the new one has | Otherwise young-pod memory makes every new version look worse. |
| 0029 | Agent tools pinned to the run's namespace. PromQL needs exactly `namespace="…"` (cluster-wide only for `node_*`-like metrics). kubectl refuses `-A`, `-f`, `--raw`, watch, and any flag not on the allowlist. | Strict: some valid questions get refused. |
| 0030 | Validator: 1% tolerance, only declared unit scaling, integers ≤ 10 in prose exempt, brief facts citable | Too strict drops good findings; too loose lets numbers through. Re-checked on two real runs (testing report). |
| 0031 | Local investigations: in-cluster queue, laptop worker runs `claude -p` with the agent identity and MCP tools only | Dev topology; production uses the SDK runner. |
| 0034 | **Option B built**: a separate `deploy-impact-investigator` Deployment runs as SA `deploy-impact-agent` (projected 1h token, no automount, read-only root fs, NetworkPolicy), self-checks at start, idles without claiming when no agent runtime exists. Option A (mounting the token into the service pod) rejected. **Option C** (the reviewer's idea: a separate tools pod, MCP over HTTP with a bearer token) is written up with a comparison table. | Your security review: B vs C. Live check: get secrets / patch / delete → 403 from inside the pod. |
| 0035 | Playbooks live in `playbooks/` in this repo until the separate repo exists. The 5 seeds are `approved_by: pending-human-review`. | A human should read and approve each seed. |
| 0036 | Trigger funnel: severity from labels (critical first, info → digest). New `DeployImpactMemoryForecast` alert. Team alerts opt in with `agent="investigate"`. `send_resolved: true`. Per-investigation timeline. Non-critical flags wait for an active rollout's first checkpoint. | New routing behaviour in Alertmanager. Severity mapping. The forecast horizon (6h trend, 4h ahead). |
| 0038 | **Two-way Slack**: a signed (HMAC v0, ≤ 300 s) thread reply → one follow-up investigation answered in the same thread with the previous findings as context; ≤ 3 per thread; question numbers never citable; 👍/👎 → a vote per user per job, counts (not names) go into the next brief. Fails closed (503) without a signing secret. Dev uses synthetic message `ts` + `dev/slack-sim.py`; **no real Slack**. | Reaction lists, the follow-up cap, and that the real poster still has to be wired. |
| 0037 | Sandbox guard (read allowlist, no directory fds, `fork_exec` stubbed, endpoint allowlist). Fail-closed agent identity. Retries: a claim is an attempt; backoff; unknown cost charged at the maximum. | Security-relevant defaults. |

## Recorded for reference (low risk)

| # | Decision |
|---|---|
| 0003 | kind with one worker; host DLP proxy unset for kind nodes |
| 0004 | Tool binaries in `dev/bin`; k6 runs in-cluster |
| 0006 | demo/podinfo `min_requests` override 500 (about 7 rps demo traffic) |
| 0008 | Workers claim jobs themselves; the poller runs in the scheduler process |
| 0009 | Rollback: old job `rolled_back`, plus a new review for the image rolled back to |
| 0010 | Synthetic OOM events from pod status (the kubelet emits no OOMKilled Event) |
| 0011 | Memory check uses working set per pod |
| 0014 | Artifacts on one RWO local-path PVC shared by both replicas (dev only) |
| 0015 | Version timeline from deploy_review jobs; the version running before we started counts as stable |
| 0018 | `dev.time_scale` shortens checkpoints and baselines, floored at 3 min |
| 0019 | Flags and dispatcher built before investigation jobs |
| 0021 | Postgres outside the Argo app, dev-only password |
| 0022 | podinfo feature flags via ConfigMap (`dev/flags.sh`) |
| 0023 | Recorded `deploy_impact:*` series are the default source |
| 0024 | Image label from `kube_pod_container_info` status `image` |
| 0025 | Discovery uses PromQL only |
| 0026 | No company tools; the Slack publisher renders Block Kit to files only |
| 0027 | Extra dependencies: croniter, pydantic, pyyaml |
| 0032 | Investigation job states and budgets |
| 0033 | Node inspector reads files only; df and kubelet logs are limited |

## Things I did not do, or that you should know
- **No Slack, Jira or Confluence** was touched. Company (workspace-ai) hooks kept asking to sync; I ignored them,
  as you asked. Safety hooks that blocked commands were obeyed, not bypassed.
- **Built in this round**: two-way Slack (0038), the daily digest report (`daily-digest`, 09:00: info-severity
  signals grouped per app/family/signal + an investigations summary with cost), and the in-cluster agent identity (0034 B).
- **Not run yet**: the 24h noise baseline (the cluster is only hours old), the production SDK runner (no API key,
  by design), a real Slack app (needs a bot token, signing secret and a public URL).
- **New explainer docs**: `README.md`, `docs/EXPLAINING-IT.md`, `docs/ARCHITECTURE.md`, `docs/FAILURE-MODES.md`,
  plus READMEs on the `gitops` and `demo-src` branches.
- **Citable brief numbers narrowed**: only the detector's `summary`, `facts` and `links` in a brief can back a
  finding. Before, the whole brief counted, including random job ids, which could back an invented number.
  All real runs re-validated with the same results.
- **Slack test workspace**: you lifted the "no real Slack" rule for one throwaway workspace (app `vigil`). Its
  credentials are in `local-secrets.yaml` (git- and docker-ignored, mode 600) and in the kind Secret
  `deploy-impact-slack`, never in git. The real poster and the Socket Mode bridge wait for the `xapp-` token and a channel.
- **Onboarding/offboarding**: `docs/ONBOARDING-AND-OFFBOARDING.md`. Exclusion now also stops alert-driven
  investigations, and namespace globs work everywhere.
- **Code style**: following your note, code, tests and config no longer contain plan, phase or decision numbers.
  Those live only in `docs/`. The rule is now in `CLAUDE.md`.
- **Agent cost so far**: two real investigations, $0.0148 and $0.0216 (haiku), plus a $0.0007 CLI smoke test.
- The investigation transcripts stay local (git-ignored) because the repo is public.
