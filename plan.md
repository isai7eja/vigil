# Deploy Impact & Cluster Health Agent — Execution Plan

## How to use this plan (instructions for Claude Code)

- Work one phase at a time, in order. Keep `docs/progress.md` updated (done / next / problems).
- All design decisions are already made (Section 3). Do not ask the human to make them. If reality contradicts
  a decision (e.g. a metric does not exist), record it in `docs/decisions/` with the alternative you chose and continue.
- Stop only at the three **APPROVAL GATES**: summarize what was done and wait for "continue".
- Every step has a verification. If it fails, stop, report what broke, do not work around it silently.
- Never add a dependency on a paid LLM API. Everything must work with no LLM (Section 2.6).

---

## 1. What we are building

One engine with **two modes**, both configurable:

1. **Deploy review (event-driven).** When a new image tag is rolled out, a job is created for that deploy.
   It wakes up at checkpoints after the rollout, compares new vs old version (traffic-normalized), links the
   code changes, and publishes a verdict. Final checkpoint adds a right-sizing recommendation for that version.
2. **Periodic health report (time-driven).** On a configurable schedule (e.g. daily, weekly) per scope
   (cluster / namespace / deployment), a job reviews utilization vs requests, trends and growth, storage fill
   forecasts, OOMs and restarts, cost waste, and the deploy verdicts of the period.

Both modes are the same thing underneath: **a job = a task spec + a wake-up time.** The worker executes any
job through the same pipeline: collect → evaluate → narrate → publish.

## 2. Architecture

```
  Argo CD Notifications ──┐
  CI step (curl POST)  ───┼──► Intake API ──► creates deploy_review job ─┐
  Argo poller (fallback) ─┘                                              │
                                                                          ▼
  schedules.yaml ──► Scheduler ──► creates periodic_report jobs ──► Job store (Postgres)
                       │                                                  │
                       └── every 30s: pick due jobs/checkpoints ◄─────────┘
                                         │
                                         ▼
                 Worker: collect (PromQL, events, git) → evaluate (rules) → narrate → publish
                                         │
                     Event collector ────┘ (stores k8s events; always on)
```

### 2.1 Components

| Component | Responsibility |
|---|---|
| Intake API | Receives "deploy happened" events. Dedupes. Creates one deploy_review job per (deployment, new image) |
| Argo poller | Every 2 min lists Argo Applications; creates jobs for image changes the webhook missed |
| Scheduler | Loop every 30s. (a) Materializes periodic_report jobs from cron expressions. (b) Picks jobs whose `next_run_at` is due |
| Job store | Postgres: jobs, checkpoint results, events, schedules state |
| Worker | Runs the task spec. Stateless; any worker can run any job; uses `SELECT ... FOR UPDATE SKIP LOCKED` |
| Event collector | Watches Kubernetes events, stores OOMKilled / Evicted / BackOff / FailedScheduling before they expire (~1h) |
| Publishers | stdout, markdown file, Slack webhook, Jira comment, GitHub PR comment |

Deployed as: one Deployment `deploy-impact` (processes: `api`, `scheduler`, `worker`), one Deployment
`event-collector`, Postgres. Locally the same, in kind. Where and how it runs: Section 2.7.

### 2.2 Why CI does not schedule its own cron per deploy

The idea "CI/CD schedules a hook/cron that runs after some time" is kept, but CI only **notifies**; the waiting
lives in our scheduler. Reasons:
- With GitOps, CI finishing ≠ rollout finished. Argo applies changes later and asynchronously. Only Argo and
  the cluster know when the rollout completed, and the clock must start there.
- A per-deploy Kubernetes CronJob or a CI job that sleeps for hours clutters the cluster, is lost on restarts,
  and cannot handle "v3 deployed before v2's checks finished" (supersede) or rollbacks.
- One scheduler with jobs as rows survives restarts, dedupes, and handles supersede/rollback in one place.

So both entry points exist: Argo CD Notifications webhook (primary) and a CI step
`curl -X POST $INTAKE/deploys -d '{...}'` (for pipelines outside Argo). Both just enqueue.

### 2.3 Task specs ("the prompt that tells the agent what to do")

Each job carries a **structured task spec**, not free text. The spec decides what is computed; this keeps
results deterministic and testable. An optional `focus` text field is passed only to the narrator.

```yaml
# config/tasks.yaml
deploy_review:
  enabled: true
  checkpoints: [15m, 1h, 24h, 7d]        # 15m = early warning only, publishes only if clearly bad
  min_requests: 2000                     # below this: insufficient_data, re-check at next checkpoint
  compare: [old_vs_new_image, same_window_last_week]
  checks: [cpu_per_request, memory_per_request, latency_p95, error_rate, throttling, restarts_oom]
  final_checkpoint_extras: [right_sizing]
  publish: [stdout, file, github_pr, jira]
  overrides:                             # per-namespace or per-deployment
    payments/checkout: { checkpoints: [15m, 1h, 6h, 24h, 7d], min_requests: 5000 }

periodic_reports:
  - name: daily-namespace-health
    schedule: "0 9 * * 1-5"              # cron, cluster timezone
    scope: { namespaces: ["*"] }
    window: 24h
    checks: [utilization_vs_requests, growth_trend, storage_fill_forecast, restarts_oom,
             deploy_verdicts_summary, top_waste]
    publish: [file, slack]
  - name: weekly-right-sizing
    schedule: "0 8 * * 1"
    scope: { namespaces: ["*"] }
    window: 7d
    checks: [right_sizing, cost_waste]
    publish: [file, jira]
    focus: "Prioritize the 10 largest savings."

dev:
  time_scale: 60                         # local only: 1h checkpoint runs after 1 min
```

Config is loaded from a file (a ConfigMap in-cluster), validated on startup with clear errors, and hot-reloaded.

### 2.4 Job model

- `deploy_review` states: `waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data`
- `periodic_report` states: `scheduled → running → completed | failed` (failed retries 3x with backoff)
- Common fields: id, type, spec (JSON snapshot of the task spec at creation), scope, state, next_run_at,
  attempts, results (JSON per checkpoint/run), created_at.
- deploy_review extra fields: cluster, namespace, deployment, argo_app, old_image, new_image, gitops_revision,
  old_source_sha, new_source_sha, sync_at, rollout_completed_at.

### 2.5 How the two modes share work

- Periodic reports include the verdicts of all deploy reviews that finished in their window.
- Periodic right-sizing only uses data from the **current version** (since its rollout). Deployments whose
  version is younger than the report window are listed as "too new, pending deploy review" instead.
- Both use the same analyzer queries, so numbers are always consistent between the two.

### 2.6 Narration without an LLM

`Narrator` interface, selected by one config line: `narrator: template | claude_code | api` plus `narrator_model`.

- `TemplateNarrator` — default, required, no LLM. Also the automatic fallback if an LLM narrator fails,
  times out (30s) or returns text that fails the number-traceability check. Narration never blocks a verdict.
- `ClaudeCodeNarrator` — local laptop / kind only (runs on a personal subscription; never in a shared
  deployment). Runs in a fresh empty temp directory so no project CLAUDE.md, settings or hooks load, with the
  analyzer JSON on stdin:
  ```
  claude -p --model haiku \
    --tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
    --system-prompt-file config/narrator_prompt.md \
    --max-turns 1 --output-format json
  ```
  Read the `result` field; treat a non-zero exit code or an error result as failure → fallback.
  Note: `--mcp-config '{}'` is rejected; the empty config must be `{"mcpServers":{}}`.
- `ApiNarrator` — when API credits or an approved org endpoint exist. Sends the same system prompt file and
  the same user message to the Messages API via the Anthropic SDK (~15 lines). Switching = change config only.

Both LLM narrators share `config/narrator_prompt.md` and one `build_narration_input(analysis_json)` function,
so prompt, input and tests are identical across paths. A test asserts every number in narrated text exists
in the analyzer JSON.

### 2.7 Deployment topology

The service runs **in the same cluster as the application services, but as its own independent application**:

- **Own namespace** `deploy-impact`, never inside an application's namespace or Helm chart.
- **Own Argo CD Application** (own path in the GitOps repo, own sync). Application deploys never redeploy
  this service, and this service's deploys never touch applications.
- **One instance per cluster**, not one per application. Per-app copies would duplicate jobs, need N sets of
  credentials, and could not produce cluster-wide periodic reports.
- **Cluster-wide read-only access** through a ClusterRole (`get/list/watch` on pods, replicasets,
  deployments, events, namespaces; no secrets).
- **Protected from the pressure it is measuring:** explicit requests/limits, a PriorityClass above normal
  application workloads, a PodDisruptionBudget for `api`, and Postgres on a PVC. If the cluster is starved,
  the reviewer must not be the first pod evicted.
- **Excludes itself** from reports and deploy reviews by default (`exclude_namespaces: [deploy-impact,
  monitoring, argocd, kube-system]` in config), so its own resource usage does not appear as application findings.
- **Survives its own redeploys:** jobs are rows, the worker is stateless, the event collector resumes from the
  last stored resourceVersion. Restarting the service mid-job must not lose or duplicate work.
- **Not an alerting system:** if the whole cluster is down, this service is down too. That is acceptable;
  outage alerting stays with Prometheus Alertmanager / Kfuse alerts.
- **Multi-cluster later:** one instance per cluster, each tagging results with its cluster name; a shared
  database or central report view can be added without changing the design.

## 3. Decisions (made — do not ask)

| # | Question | Decision |
|---|---|---|
| D1 | Argo CD or Argo Rollouts | Plain Argo CD + Deployments. Keep an interface so Argo Rollouts can be added later |
| D2 | Image → source commit | Tag contains the short SHA (e.g. `v1.4.0-a1b2c3d`), parsed with a configurable regex. If not parseable, read the OCI label `org.opencontainers.image.revision`. If neither: verdict without code references, never fail the job |
| D3 | GitHub or GitLab | `GitProvider` interface. Implement GitHub first; GitLab second (same interface) |
| D4 | Metrics backend | `MetricsSource` interface. Prometheus HTTP API now; Kfuse PromQL endpoint later with identical queries |
| D5 | Retention / scrape | Assume 15d retention, 30s scrape. On startup, read Prometheus runtime/flags; if retention < longest window in config, log a warning and cap that window |
| D6 | Cost rates | Config values with placeholder defaults: 0.04 USD per vCPU-hour, 0.005 USD per GB-hour. Reports state they are placeholders until replaced |
| D7 | LLM | None required in v1. Default `template`; `claude_code` (Haiku via `claude -p`) for local experiments; `api` later by config change only (Section 2.6) |
| D8 | Dev GitOps repo | Private GitHub repo `deploy-impact-gitops` (manifests for the demo app), watched by local Argo CD |
| D9 | Demo app | OpenTelemetry Astronomy Shop if ≥12 GB RAM free, else podinfo. Decide automatically in Phase 1 and record it |
| D10 | Publishing in dev | stdout + markdown files in `reports/`. Slack/Jira/GitHub publishers built but pointed at sandbox targets or disabled |
| D11 | Language / stack | Python 3.12, uv, FastAPI (intake), SQLAlchemy + Alembic, Postgres 16, httpx, kubernetes client, pytest |
| D12 | Scope v1 | One cluster, Deployments only |
| D13 | Where it runs | Same cluster as the apps, own namespace `deploy-impact`, own Argo CD Application, one instance per cluster (Section 2.7) |

## 4. Findings the code must respect (copy the metric rules into CLAUDE.md)

- Memory: `container_memory_working_set_bytes`, never `container_memory_usage_bytes`.
- Always filter `container!="", container!="POD"` (pod-level and pause-container series double count).
- CPU `container_cpu_usage_seconds_total` is a counter: always `rate(...[5m])`.
- Throttling: `container_cpu_cfs_throttled_periods_total` / `container_cpu_cfs_periods_total`.
- Requests/limits: `kube_pod_container_resource_requests` / `..._limits` (kube-state-metrics).
- Pod → Deployment: join `kube_pod_owner` → `kube_replicaset_owner`. Never pod-name prefixes.
- Version per container: `image` label of `kube_pod_container_info`; compare old-image vs new-image pods during rollouts.
- Network is per pod; PVC usage per volume (`kubelet_volume_stats_used_bytes` / `_capacity_bytes`).
- Kubernetes events expire after ~1h and are not in Prometheus → event collector.
- Short spikes fall between scrapes → OOMKills come from events, not graphs.
- Old pods' `kubectl logs` vanish after a rollout → before/after logs must come from Kfuse (later slice).
- Time-of-day bias → normalize per request AND compare against the same window last week.
- Low traffic → `min_requests`, else `insufficient_data`.

---

## Phase 1 — Machine prerequisites

Install/verify: Docker, kind, kubectl, Helm, argocd CLI, Python 3.12, uv, git, gh (GitHub CLI), Claude Code.
Measure free RAM/CPU and apply D9. Record versions and the D9 result in `docs/progress.md`.

## Phase 2 — Repo init and safety (guardrails before any cluster command)

1. `git init`; dirs: `src/deploy_impact/`, `tests/fixtures/`, `config/`, `dev/`, `docs/decisions/`, `reports/`, `.claude/`.
2. `.gitignore`: `.claude/settings.local.json`, `dev/kubeconfig-*`, `.env*`, `.venv/`, `__pycache__/`, `reports/`.
3. `pyproject.toml` (uv) with D11 deps; dev deps ruff, pytest, pytest-cov.
4. Claude sessions use `KUBECONFIG=./dev/kubeconfig-kind` only.
5. `.claude/settings.json`:
   - deny reading `~/.kube/**`, `.env*`, `*credentials*`
   - PreToolUse hook `.claude/hooks/guard-kubectl.sh`: blocks `kubectl`, `helm`, `argocd` unless context starts with `kind-` (exit 2 + message)
   - PostToolUse hook: `ruff format` + `ruff check --fix` on edited Python files
   - Stop hook: `pytest -q` when Python changed (respect `stop_hook_active`)
6. `CLAUDE.md` (< 60 lines): Section 1 in one paragraph, job states, Section 4 rules, "LLM never computes numbers", commands.
7. `.claude/agents/promql-reviewer.md`: tools Read, Grep, Glob only. Reviews every new/changed PromQL against Section 4. Output MUST / SHOULD / NIT with file:line.

Verify: a kubectl call against a non-kind context is blocked; reading `~/.kube/config` is denied.

**APPROVAL GATE 1** — guardrails demonstrated. Then first commit.

## Phase 3 — Local environment (`dev/`)

1. kind cluster `deploy-impact` (1 control plane, 2 workers).
2. kube-prometheus-stack (Helm). Verify kubelet/cAdvisor, kube-state-metrics, node-exporter targets UP.
3. ingress-nginx with metrics, scraped. Verify request rate + latency series.
4. Argo CD (Helm) with notifications. Verify API via port-forward.
5. Create the D8 GitOps repo with the demo app manifests; Argo Application pointing at it.
6. Deploy the D9 demo app through Argo. Its bundled Prometheus/Grafana must not conflict with kube-prometheus-stack (check chart values). If resources run out, switch to podinfo and record it.
7. Confirm traffic (demo load generator, or k6 for podinfo).
8. Build our own images of one service (recommendation, or podinfo): `v1.0.0-<sha>` normal, `v2.0.0-<sha>` memory leak on by default, `v3.0.0-<sha>` normal again. Load into kind. Tags follow D2.
9. `dev/flags.sh` flips demo feature flags (patch flagd ConfigMap) — OTel demo only.
10. Postgres in-cluster (Helm or a simple StatefulSet) for the job store.
11. `dev/README.md`: exact create/teardown commands.

Verify with real output: per-container working-set memory + CPU rate; requests/limits; `image` label;
ingress p95 latency; Argo app Synced + Healthy. Then tear down and rebuild from `dev/README.md` alone.

## Phase 4 — Explore and measure

1. Confirm label names (`node` vs `instance`), duplicate series, `image` label format.
2. Write + verify pod → ReplicaSet → Deployment join.
3. Trigger a rollout; record how completion appears in Argo (sync + health) and Kubernetes (updated/available replicas, observed generation).
4. Point Argo Notifications at a local echo endpoint; save `on-deployed` and `on-sync-succeeded` payloads.
5. Noise baseline: run unchanged ≥ 24h (or ≥ 6h with `time_scale`, noted as reduced confidence). Per service and hour of day: variance of CPU/request, memory/request, p95 latency, error rate.
6. Set default thresholds = max(3 × observed std-dev, fixed floor: 10% CPU/memory, 15% latency, +0.5pp errors). Record in `docs/findings.md`.
7. Save query responses and webhook payloads to `tests/fixtures/`.

## Phase 5 — Design (`docs/DESIGN.md`, plan mode)

Write the detailed design from Section 2 + Phase 4 findings: DB schema and migrations, state machines with
transition rules, analyzer input/output JSON schema, verdict rules, check registry (each check = a function
taking scope + window → typed result), GitProvider, MetricsSource, Narrator and Publisher interfaces,
config schema with validation, error handling and retries, idempotency (dedupe key = deployment + new image).

**APPROVAL GATE 2** — design reviewed before service code.

## Phase 6 — Build in thin slices

Each slice: unit tests on fixtures + one end-to-end run on kind. promql-reviewer on any query change.
From slice 2 onward, the service runs inside kind exactly as in production: image built locally, deployed
through its own Argo CD Application into namespace `deploy-impact` with the ClusterRole, PriorityClass and
PDB from Section 2.7. The CLI stays available for manual runs.

1. **Analyzer + check registry + CLI.** `deploy-impact check --deployment X --window 1h` and
   `deploy-impact report --namespace Y --window 24h` print JSON + template text.
   Accept: v1→v2 shows memory regression; v1→v1 (new tag) shows no change.
2. **Job store + scheduler + worker.** Both timer kinds: checkpoints and cron schedules from `config/tasks.yaml`;
   `time_scale` for dev. Accept: kill/restart worker mid-job loses nothing; two workers never run the same job.
3. **Intake.** Argo Notifications webhook, CI `POST /deploys`, Argo poller fallback, dedupe, rollout-completion
   detection. Accept: one GitOps commit → exactly one job, correct timestamps, whichever path fires first.
4. **Supersede and rollback.** Accept: v3 mid-window → v2 superseded with partial results; Argo rollback → rolled_back, early findings kept.
5. **Event collector.** Accept: v2 OOMKill appears in the next checkpoint result.
6. **Periodic checks.** utilization_vs_requests, growth_trend, storage_fill_forecast (linear fit on PVC usage,
   days until full), restarts_oom, deploy_verdicts_summary, top_waste. Accept: daily report generated on schedule with all sections.
7. **Code references.** D2 SHA resolution → GitHub compare → commits, PRs, Jira keys (regex on messages/branches), changed files.
8. **Narration.** TemplateNarrator polished for both modes; ClaudeCodeNarrator exactly as in Section 2.6;
   ApiNarrator stub with the same input builder (not enabled); fallback + 30s timeout; number-traceability test.
   Accept: with `narrator: claude_code`, a v2 verdict is narrated by Haiku; killing the CLI mid-run falls back
   to the template without failing the job.
9. **Publishers.** stdout, file, Slack webhook, Jira comment, GitHub PR comment (sandbox targets in dev).
10. **Right-sizing.** Deploy mode at final checkpoint; periodic mode weekly; current-version-only rule (2.5);
    request = p95 × 1.2, limit = peak × 1.3 (configurable); savings with D6 rates; every recommendation cites its numbers.
11. **Kfuse links (later).** Trace/log links for service + version + window.

## Phase 7 — Scenario tests (skill `/simulate-deploy`)

Commits the image change to the GitOps repo, waits for Argo sync + rollout, runs load, uses `time_scale`, checks the expected outcome.

| Scenario | Expected |
|---|---|
| No-op deploy (same code, new tag) | No significant change (most important: false alarms destroy trust) |
| v2 memory leak | Memory regression; OOM listed if it occurs |
| CPU regression (adHighCpu code path or podinfo stress) | CPU regression |
| Deploy during low traffic | insufficient_data, re-checked at next checkpoint |
| v3 deployed mid-window | v2 superseded |
| Argo rollback | rolled_back, early findings kept |
| Flag flip + unrelated deploy together | Deploy not blamed for the flag's effect (compare vs last week + old/new pods side by side) |
| Webhook dropped | Poller still creates the job |
| Daily periodic report | Generated on schedule, includes deploy verdicts of the day |
| Version younger than 7d in weekly right-sizing | Listed as "too new", no recommendation |
| Our own service redeployed while 5 jobs are mid-checkpoint | No job lost, none run twice, events resume without gaps |
| Demo app namespace under memory pressure | Our pods keep running (PriorityClass), demo pods are evicted first |
| Reports after a full day | Contain no findings about `deploy-impact`, `monitoring`, `argocd`, `kube-system` |

## Phase 8 — Path to production

1. Deploy per Section 2.7 into the target cluster: own namespace and Argo CD Application, read-only ClusterRole (`get/list/watch` pods, replicasets, deployments, events, namespaces; no secrets), read-only Argo CD account, read-only git token, PriorityClass, PDB.
2. Staging cluster first.
3. Shadow mode 2–3 weeks: compute and store, publish only to files. Compare with engineers' conclusions; false alarm rate is the key metric (target < 1 in 10 verdicts).

**APPROVAL GATE 3** — before publishing anywhere real.

---

## Claude Code skills to create

- `/simulate-deploy <scenario>` — Phase 7.
- `/investigate-deploy <job-id>` — interactive deep dive on a flagged deploy with a human present: job JSON,
  extra PromQL, git compare diff, and (when connected) Kfuse traces/logs via its read-only MCP server.
