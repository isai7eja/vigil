# Deploy Impact & Cluster Health Agent — Execution Plan (Revision 3.1)

## 0. How to use this plan (instructions for Claude Code)

- Read `docs/progress.md` first. Work that is already built and passing stays; do not rewrite working modules
  wholesale. Apply Revision 3 changes (Section 0.1) to existing code, then continue with the new phases.
- Work one phase / slice at a time. Keep `docs/progress.md` updated: done, next, open problems.
- All design decisions are made (Section 3). Do not ask the human to make them. If reality contradicts a
  decision, record the problem and the alternative you chose in `docs/decisions/`, then continue.
- Stop only at **APPROVAL GATES**: summarize what was done, show evidence (test output, verdicts, Slack
  previews), wait for "continue".
- Every step has a verification. If it fails, stop and report. Never work around a failure silently.
- **Code quality is a requirement, not a preference.** Follow Section 5 for every line you write. The
  `code-reviewer` subagent checks each slice before it is marked done.
- Verify any CLI flag or SDK call against the installed version (`claude --help`, package docs) before relying on it.

### 0.1 What changed in Revision 3

1. **Fast shipping:** continuous monitoring becomes the backbone. Deploy reviews become short (until superseded)
   with batch reviews for versions that ship faster than the review window. Right-sizing moves to rolling
   per-Deployment data. (Section 2.4)
2. **Per-app configuration** through Deployment annotations. (Section 2.6)
3. **Data organization** by cluster → namespace → app for every stored record, artifact, script and profile. (Section 2.8)
4. **Investigator agent:** an LLM with a tool harness, woken only when the detector flags something. It queries,
   runs saved or ad-hoc scripts in a sandbox, proposes new scripts, and posts evidence-backed findings to Slack. (Sections 2.9–2.13)
5. **One harness interface, two runtimes:** Claude Code CLI (`claude -p`) locally, Claude Agent SDK with an API
   key in production. Same tools, same prompts, same output contract. (Section 2.10)
6. **Code quality standards** for all code. (Section 5)
7. Phase numbers changed: old Phase 7 (scenarios) → Phase 9, old Phase 8 (production) → Phase 10.
8. **Read-only everywhere (amendment):** the agent may use `kubectl` and inspect nodes, but every machine,
   API and credential it can reach is read-only. Enforced by credentials first, command allowlists second. (Section 2.16)
9. **Reuse existing systems (Section 2.15):** Prometheus recording rules precompute per-Deployment numbers;
   Prometheus alert rules + Alertmanager become an investigation trigger; Kubernetes events come from Kfuse
   when it already stores them, our own collector only as fallback. Our service adds only what neither has.

---

## 1. What we are building

A service that lives in each cluster and watches every application in it, in three layers:

1. **Signals (mostly existing systems).** Prometheus collects and stores metrics and, through recording
   rules we ship, precomputes per-Deployment numbers; its alert rules fire obvious problems through
   Alertmanager. Argo CD / CI report deploys. Kubernetes events come from Kfuse (or our fallback collector).
   Our service collects no metrics itself; it only queries.
2. **Detector (deterministic).** Rules and seasonal baselines decide what is normal. It produces deploy
   verdicts, scan anomalies, trends, storage forecasts and right-sizing numbers, and decides **when** an
   investigation is worth running.
3. **Investigator (LLM agent, on demand).** Given a structured brief, it decides **how** to investigate:
   queries metrics, events, code changes and traces/logs, runs saved or ad-hoc scripts in a sandbox,
   renders charts, and posts findings to Slack where every claim carries its ground truth
   (chart, query, metric values, code URL, trace/log link).

The detector's numbers are the source of truth. The agent explains and digs deeper; it never invents numbers.

## 2. Architecture

### 2.1 Overview

```
 Argo CD Notifications ─┐
 CI POST /deploys ──────┼─► Intake API ─► deploy_review / batch_review jobs ─┐
 Argo poller ───────────┘                                                    │
 Alertmanager webhook ──► Intake API ─► flag ─► Investigation dispatcher ─────┤
 Prometheus recording rules (deploy_impact:*) ─► queried by scans/reviews     │
 config/tasks.yaml ─► Scheduler ─► scan jobs (every 5m) + report jobs (cron) ─┤
                                                                              ▼
                                                                    Job store (Postgres)
                                                                              │
                        Worker: collect → evaluate (Detector) → publish ◄─────┘
                                           │ flagged?
                                           ▼
                           investigation job ─► AgentRunner (claude -p | Agent SDK)
                                                     │  tools via MCP
                                                     ▼
                        Tool server (MCP) ─► Prometheus · Kubernetes (read) · GitHub · Kfuse links
                              │                 Sandbox (playbooks / ad-hoc scripts, read-only)
                              ▼                 Artifact store (results, charts, evidence)
                        submit_findings ─► Evidence validator ─► Slack publisher
 EventSource: Kfuse (if it stores k8s events) | fallback collector ─► Postgres
```

### 2.2 Components

| Component | Responsibility |
|---|---|
| Intake API | Receives deploy events (Argo webhook, CI POST). Dedupes. Creates review jobs |
| Argo poller | Every 2 min lists Argo Applications; catches missed webhooks |
| Scheduler | Every 30s: materializes scan/report jobs from config, picks due jobs |
| Worker | Stateless. Runs any job. Claims with `FOR UPDATE SKIP LOCKED` + lease |
| Detector | Deterministic checks and verdict rules; emits flags with fingerprints |
| Investigation dispatcher | Turns flags into investigation jobs; applies dedupe, cooldown, budgets |
| AgentRunner | Runs the investigator through a harness (CLI or SDK); same contract for both |
| Tool server (MCP) | The only way the agent touches anything. Read-only tools; records evidence |
| Sandbox runner | Executes playbooks and ad-hoc scripts in an isolated, read-only container |
| Artifact store | Stores query results, charts, scripts, evidence, reports by scope (Section 2.8) |
| Playbook library | Git repo of approved, reusable scripts; agent proposes additions by PR |
| Evidence validator | Rejects any finding not backed by evidence recorded in the same run |
| Recording + alert rules | `PrometheusRule` resources shipped in our Helm chart (GitOps-deployed, never created by the service or agent) |
| Alertmanager receiver | Intake endpoint `POST /alerts` for Alertmanager webhooks; maps alerts to scoped flags |
| EventSource | Interface for Kubernetes events: `KfuseEventSource` when Kfuse ingests them, else `CollectorEventSource` |
| Event collector (fallback) | Runs only when `KfuseEventSource` is not available; stores events before they expire (~1h) |
| Publishers | stdout, file, Slack, Jira, GitHub PR comment |

### 2.3 CI and Argo only notify

CI or Argo never schedule their own delayed checks. With GitOps, CI finishing is not the rollout finishing;
only Argo and the cluster know that. A sleeping CI job or per-deploy CronJob is lost on restarts and cannot
handle supersede or rollback. Entry points (Argo webhook, CI `curl POST /deploys`, poller) only enqueue.

### 2.4 Fast shipping: continuous backbone, short deploy reviews

Tags change faster than long review windows. The two flows answer different questions:

- **Continuous scan** ("is this app healthy and efficient over time?") — every 5 min per Deployment,
  reading the `deploy_impact:*` recording-rule series (2.15), not raw container series.
  Compares current metrics with a seasonal baseline: median and MAD of the same hour-of-week over the last
  7 days. Flags only after N consecutive anomalous scans (default 3) to avoid flapping. Owns all long-term
  work: trends, storage fill forecasts, right-sizing, cost.
- **Deploy review** ("did this change make it worse?") — short checkpoints, default `[15m, 1h]`, ends when
  superseded. Compares new-image pods vs old-image pods during rollout, then new version vs the
  **last stable version** (most recent version that ran ≥ 1h without a regression verdict), plus same window last week.
- **Batch review** — when versions are superseded before their first full checkpoint, consecutive short-lived
  versions are grouped into a deploy train and reviewed together: "v2.4…v2.7 vs last stable v2.3",
  with a combined git compare. Created automatically when ≥ 2 versions in a row were superseded early.
- **Right-sizing** runs on rolling per-Deployment data (default 7d). If a deploy verdict in the window shows
  a significant usage change, the window starts at that version. Under 24h of data → "low confidence".
- Deploys appear as markers on scan timelines and charts.

### 2.5 Task specs (`config/tasks.yaml`)

Structured specs decide what is computed. Free-text `focus` fields go only to the narrator/agent.

```yaml
defaults:
  exclude_namespaces: [deploy-impact, monitoring, argocd, kube-system]

scan:
  interval: 5m
  checks: [cpu_per_request, memory_per_request, latency_p95, error_rate, throttling, restarts_oom,
           storage_fill_forecast]
  anomaly: { baseline_days: 7, consecutive_scans: 3 }

deploy_review:
  checkpoints: [15m, 1h]
  min_requests: 2000
  last_stable_min_runtime: 1h
  batch_after_superseded: 2

reports:
  - name: daily-health
    schedule: "0 9 * * 1-5"
    scope: { namespaces: ["*"] }
    window: 24h
    checks: [utilization_vs_requests, growth_trend, storage_fill_forecast, restarts_oom,
             deploy_verdicts_summary, top_waste]
    publish: [slack]
  - name: weekly-right-sizing
    schedule: "0 8 * * 1"
    scope: { namespaces: ["*"] }
    window: 7d
    checks: [right_sizing, cost_waste]
    publish: [slack, file]

investigations:
  enabled: true
  triggers: [deploy_regression, batch_regression, scan_anomaly, oom_burst, storage_forecast_lt_7d]
  cooldown_per_fingerprint: 2h
  max_concurrent: 2
  max_per_hour: 6
  max_turns: 25
  max_budget_usd_per_run: 1.00      # enforced by the SDK runner; passed to the CLI where supported
  daily_budget_usd: 20.00
  allow_adhoc_scripts: true

harness:
  runner: claude_cli                # claude_cli | agent_sdk
  model: haiku                      # sonnet recommended in production

narrator: template                  # template | claude_code | api

dev:
  time_scale: 60
```

Config is a file (ConfigMap in-cluster), validated on startup with clear errors, hot-reloaded.

### 2.6 Per-app configuration (Deployment annotations)

Optional; override `tasks.yaml` for one app. Parsed and validated like config; invalid values are logged and ignored.

| Annotation | Example |
|---|---|
| `deploy-impact/exclude` | `"true"` |
| `deploy-impact/slack-channel` | `"#payments-alerts"` |
| `deploy-impact/checkpoints` | `"15m,1h,6h"` |
| `deploy-impact/min-requests` | `"5000"` |
| `deploy-impact/owners` | `"@payments-oncall"` |
| `deploy-impact/repo` | `"github.com/org/checkout"` (if not derivable from image/Argo) |
| `deploy-impact/investigations` | `"false"` |

### 2.7 Job model

Types and states:
- `deploy_review`: `waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data`
- `batch_review`: `observing → completed | superseded`
- `scan`: `running → completed | failed`
- `report`: `scheduled → running → completed | failed`
- `investigation`: `queued → running → published | no_findings | rejected | failed | budget_exceeded`

Common fields: id, type, scope (cluster, namespace, app), spec snapshot, state, next_run_at, attempts,
lease_until, results (JSON), created_at. Review fields: deployment, argo_app, old/new image, gitops revision,
old/new source SHA, sync_at, rollout_completed_at, batch_versions. Investigation fields: trigger, fingerprint,
parent_job_id, runner, model, turns, cost_usd, transcript artifact path.

### 2.8 Data organization (scope hierarchy)

Every record, artifact, script and profile is keyed by **scope = cluster → namespace → app**, where app is
the Argo Application (fallback: Deployment name). Nothing is stored without a scope.

**Database:** every table with domain data has `cluster`, `namespace`, `app` columns (nullable only for
cluster-wide rows) and a composite index on them. Queries always filter by scope.

**Artifact store** (`ArtifactStore` interface; v1 = filesystem on a PVC, S3-compatible later):

```
artifacts/
  {cluster}/
    _cluster/                              # cluster-wide reports and profile snapshots
      reports/{date}/{report_name}.md
    {namespace}/{app}/
      scans/{date}/{hour}.json             # compact scan summaries, not raw series
      reviews/{job_id}/                    # deploy and batch reviews
        analysis.json  verdict.md  charts/*.png
      investigations/{job_id}/
        brief.json                         # what the agent was asked
        evidence/{evidence_id}.json        # every tool result the agent saw
        scripts/{n}_{name}.py              # ad-hoc scripts it wrote and ran
        charts/*.png
        findings.json                      # validated findings
        transcript.jsonl                   # full harness transcript
        slack_message.json
```

Retention: scans 30d, reviews and investigations 90d, reports 180d (configurable). A daily cleanup job enforces it.

**Profiles** (refreshed by discovery, read by the agent at the start of every run):
- `profiles/{cluster}/environment.json` — available metrics and label names, Prometheus retention and scrape
  interval, Kfuse base URL and available signals, discovered exporters.
- `profiles/{cluster}/{namespace}/{app}/app.json` — Deployments and containers, metrics the app exposes,
  ingress hosts, repo URL, owners, Slack channel, typical baselines.
- `profiles/{cluster}/{namespace}/{app}/notes.md` — known issues and past findings. The agent may append
  through `save_note`; notes are marked "agent-written" with job id and date.

**Playbook library** (separate git repo `deploy-impact-playbooks`, synced read-only into the service):

```
playbooks/
  global/{name}/          # works for any app
  clusters/{cluster}/{name}/
  apps/{cluster}/{namespace}/{app}/{name}/
each {name}/:
  playbook.yaml           # name, description, inputs (typed), outputs, scope, tags, version,
                          # author (human|agent), approved_by
  run.py                  # uses only the sandbox SDK (Section 2.11)
  test_run.py             # runs against fixtures
```

Resolution order when the agent asks for playbooks: app → cluster → global; same name at a narrower scope wins.

### 2.9 Investigator agent

**Trigger:** the detector emits a flag with a fingerprint `(cluster, namespace, app, trigger, metric)`.
The dispatcher creates an investigation unless a run with the same fingerprint happened within the cooldown,
the app opted out, or a budget limit is reached (then it records `budget_exceeded` and publishes the
deterministic verdict only).

**Brief** (`brief.json`, structured): trigger, scope, the detector's facts (numbers, windows, versions),
evidence ids already available, links (git compare, Kfuse), relevant playbook names, and the task:
"explain the cause, assess impact, recommend next steps".

**Loop:** system prompt `config/prompts/investigator.md` + brief as user message. The agent reads
environment and app profiles, picks tools, may run playbooks or ad-hoc scripts, renders charts, and must
finish by calling `submit_findings`. It has no general shell, no file system and no built-in tools; MCP tools only. `kubectl` and node
inspection are available only through the read-only tools in 2.11, under the rules of 2.16.

**Findings contract** (`submit_findings` input):

```json
{
  "summary": "one or two sentences",
  "findings": [
    {"claim": "...", "severity": "high|medium|low|info",
     "evidence_ids": ["ev_..."], "numbers": [{"name": "...", "value": 0.0, "unit": "..."}]}
  ],
  "suspected_changes": [{"url": "...", "reason": "..."}],
  "next_steps": ["..."],
  "proposed_playbooks": ["pr_url"]
}
```

**Evidence validator** (deterministic, after the run): each finding must reference evidence ids recorded in
this run; each number must match a value in that evidence (tolerance for rounding); each URL must come
from a tool result. Invalid findings are dropped and logged. No valid findings → state `no_findings`,
publish the deterministic verdict only.

### 2.10 Harness compatibility: one interface, two runtimes

```
AgentRunner.run(brief, scope) -> RunResult(findings_json, transcript_path, turns, cost_usd, error)
```

Both implementations use the **same** system prompt file, the **same** MCP server config
(`config/agent-mcp.json` → our tool server, plus Kfuse MCP when configured), the **same** allowed tool list
(MCP tools only) and the **same** output contract (`submit_findings`).

- `ClaudeCliRunner` — local laptop / kind. Subprocess in an empty temp directory:
  ```
  claude -p --model <model> \
    --tools "" --strict-mcp-config --mcp-config config/agent-mcp.json \
    --allowedTools "mcp__deploy_impact__*" \
    --system-prompt-file config/prompts/investigator.md \
    --max-turns <max_turns> --output-format json
  ```
  The brief goes on stdin. Uses the developer's own Claude Code login. Never enabled in a shared deployment.
- `AgentSdkRunner` — production. Claude Agent SDK (Python) with `ANTHROPIC_API_KEY` from a Secret, same
  MCP config, prompt, allowed tools, max turns, plus per-run budget.

Switching runtime = `harness.runner` in config. A contract test runs the same fixture brief through both
runners against a stub tool server and checks both produce a valid `submit_findings` call.

### 2.11 Tool server (MCP) and sandbox

Tool server `deploy_impact` (Python MCP server, runs in the service). Every data-returning tool stores an
evidence record (id, run id, scope, kind, parameters, result artifact path, extracted numbers, link) and
returns its `evidence_id`.

| Tool | Notes |
|---|---|
| `get_environment_profile`, `get_app_profile`, `get_app_notes` | Scope-checked |
| `list_apps(namespace?)` | Within the cluster |
| `promql_query(query, start?, end?, step?)` | Range capped (≤ retention, ≤ 11k points); rejects queries without a namespace/app selector unless cluster-wide is requested |
| `get_rollout_history(app)`, `get_pod_status(app)`, `get_k8s_events(app, since)` | Read-only Kubernetes / event store |
| `kubectl(args)` | Runs real `kubectl` with the agent's read-only ServiceAccount. Allowed verbs only (2.16); output redacted; stored as evidence |
| `node_inspect(node, command)` | Runs an allowlisted read-only command on a node through the node inspector (2.16); stored as evidence |
| `git_compare(app, from_sha, to_sha)`, `git_read_file(app, sha, path)` | GitHub read-only; size-limited |
| `kfuse_link(app, signal, start, end)` | Builds trace/log URLs; Kfuse MCP tools used directly when connected |
| `render_chart(evidence_ids, title, markers?)` | PNG from recorded results, deploy markers optional |
| `list_playbooks(scope)`, `run_playbook(name, inputs)` | Approved scripts only |
| `run_adhoc_script(code, purpose)` | Only if `allow_adhoc_scripts`; saved under the investigation's `scripts/` |
| `propose_playbook(name, code, manifest)` | Opens a PR to the playbook repo; never merges |
| `save_note(text)` | Appends to app notes, marked agent-written |
| `submit_findings(...)` | Ends the run |

**Sandbox runner:** separate Deployment `deploy-impact-sandbox`. Each execution runs in a fresh subprocess
(Kubernetes Job in production if isolation needs to be stronger) with: CPU/memory/time limits (default 60s),
the **read-only agent ServiceAccount** (2.16) as its only Kubernetes identity, a NetworkPolicy allowing only
the Kubernetes API server, Prometheus, the event store API, the node inspector and the GitHub API,
read-only tokens for everything, read-only root filesystem, no writable paths except a temp dir.
Scripts may import only the standard library, `pandas`, `numpy`, the official `kubernetes` client and the
**sandbox SDK** (`deploy_impact_sdk`: `prom.query_range`, `k8s.get/list` (read verbs only), `events.list`,
`git.compare`, `node.inspect`, `emit(result)`). Output size capped. Results become evidence.

### 2.12 Narration

Unchanged roles: `TemplateNarrator` (default, fallback), `ClaudeCodeNarrator`, `ApiNarrator`, selected by
`narrator`. Used for deterministic posts (verdicts, reports) and as the fallback when an investigation fails.
`ClaudeCodeNarrator` command:

```
claude -p --model haiku --tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --system-prompt-file config/narrator_prompt.md --max-turns 1 --output-format json
```

`--mcp-config '{}'` is rejected; the empty config must be `{"mcpServers":{}}`. Narration never blocks a
verdict: failure, 30s timeout or a number not found in the analyzer JSON → template text.

### 2.13 Slack publishing

- Bot token from a Secret. Channel: app annotation → namespace default → cluster default channel.
- One thread per app per day for scans and reviews to avoid channel noise; investigations start their own
  thread and link back to the triggering verdict.
- Message (Block Kit): headline, severity, findings with their numbers, charts uploaded via Slack's external
  upload flow (`files.getUploadURLExternal` + `files.completeUploadExternal`), links (git compare, PRs,
  Kfuse traces/logs, query view), next steps, footer with job id, runner, model, cost.
- Dev: a sandbox Slack workspace or the file publisher (renders the same Block Kit JSON to `artifacts/`).
- Two-way Slack (thread replies → follow-up investigation, reactions → feedback) is a later slice (P8.10).

### 2.14 Deployment topology

Same cluster as the apps, own namespace `deploy-impact`, own Argo CD Application, one instance per cluster.
Read-only ClusterRole (`get/list/watch` pods, replicasets, deployments, events, namespaces; no secrets).
Explicit requests/limits, PriorityClass above app workloads, PDB for `api`, Postgres and artifacts on PVCs.
Excludes its own and system namespaces. Survives its own redeploys (jobs are rows, leases, collector resumes
from last resourceVersion). Not an outage alarm: if the cluster is down, so is this; Alertmanager / Kfuse
alerts cover outages. Multi-cluster: one instance per cluster, scope always carries the cluster name.

### 2.15 What Prometheus, Alertmanager and Kfuse do vs what we do

Principle: never rebuild what an existing system already does. Our service adds deploy awareness,
seasonal baselines and verdicts, the job lifecycle, investigations and publishing.

**Recording rules** (`PrometheusRule`, group `deploy-impact`, evaluated every 1m), named
`deploy_impact:<metric>:<aggregation>`. They apply the Section 4 rules once, so every consumer gets
identical numbers.

| Series | Meaning |
|---|---|
| `deploy_impact:container_cpu:rate5m` | CPU cores per container, labels `namespace, deployment, pod, container, image` |
| `deploy_impact:container_memory_working_set:bytes` | Working-set memory per container, same labels |
| `deploy_impact:deployment_cpu:sum` / `deploy_impact:deployment_memory:sum` | Per Deployment and image |
| `deploy_impact:deployment_requests:rate5m` | Requests/s per Deployment (from ingress) |
| `deploy_impact:deployment_cpu_per_request:ratio` / `..._memory_per_request:ratio` | Traffic-normalized usage |
| `deploy_impact:deployment_latency_p95:5m`, `deploy_impact:deployment_error_ratio:5m` | From ingress |
| `deploy_impact:container_throttling:ratio5m` | Throttled periods / periods |
| `deploy_impact:deployment_resource_requests:sum` / `..._limits:sum` | From kube-state-metrics |
| `deploy_impact:pvc_used:ratio` | PVC usage ratio |

The pod → ReplicaSet → Deployment join and the `image` join happen inside these rules, once. Raw-series
queries remain allowed for investigations and for checks the rules do not cover. Recorded series are
subject to the same retention as any series; windows are still capped (D5).

**Alert rules** (same `PrometheusRule`, obvious cases only), all labelled with `namespace` and `deployment`:
`DeployImpactOOMBurst` (≥ 3 OOMKilled terminations per Deployment in 15m, from
`kube_pod_container_status_last_terminated_reason` + restart counts), `DeployImpactErrorSpike`
(error ratio > 5% for 10m), `DeployImpactThrottling` (> 25% for 15m), `DeployImpactPVCFull`
(`predict_linear` reaches 100% within 7d), `DeployImpactCrashLoop`.

**Alertmanager:** a route matching `alertname=~"DeployImpact.*"` with `continue: true`, so existing team
routes still receive these alerts, to a webhook receiver at `deploy-impact-api/alerts`. Each alert becomes a
scoped flag; the dispatcher applies the usual fingerprint dedupe, cooldown and budgets. Seasonal anomalies,
deploy regressions and batch regressions stay in our detector: they need baselines, versions and context
that rules express poorly.

**Kubernetes events:** at startup and hourly, discovery checks whether Kfuse holds Kubernetes events for this
cluster (query API or MCP tools). If yes, `KfuseEventSource` is used and the fallback collector does not
start. If no (including local kind, where Kfuse is absent), `CollectorEventSource` runs. Both return the same
`K8sEvent` model, so checks and tools do not depend on the source. The choice is recorded in the environment profile.

**Kfuse:** traces and logs (links, and MCP queries when connected), Kubernetes events when available, and
later a second `MetricsSource` using the same PromQL.

### 2.16 Read-only enforcement (agent, scripts, kubectl, nodes)

**Rule: nothing the agent runs may change anything, on any machine or API.** Enforcement happens in four
layers. Layer 1 alone must be sufficient; layers 2–4 are defence in depth and audit.

**Layer 1 — Credentials that cannot write.** The agent and its scripts never hold a credential that can
change state. If a command slips through every filter, the target system still refuses it.

| System | Identity | Allowed |
|---|---|---|
| Kubernetes | ServiceAccount `deploy-impact-agent` + ClusterRole `deploy-impact-agent-readonly` | `get`, `list`, `watch` on pods, pods/log, replicasets, deployments, statefulsets, daemonsets, jobs, cronjobs, services, endpoints, endpointslices, ingresses, configmaps, events, nodes, namespaces, PVCs, PVs, storageclasses, HPAs, PDBs, `metrics.k8s.io` pods/nodes, Argo CD Applications |
| Kubernetes (never granted) | — | any write verb; `secrets`; `pods/exec`, `pods/attach`, `pods/portforward`, `pods/ephemeralcontainers` (`kubectl debug`), `nodes/proxy` (kubelet API, can exec), `serviceaccounts/token`, `impersonate`, `escalate`, `bind` |
| Prometheus / Kfuse | Read-only API token or read-only user | query APIs only |
| GitHub | Fine-grained token: contents + pull requests read; separate PR-create permission only on the playbook repo for `propose_playbook` | read |
| Postgres (if a tool queries it) | Role with `SELECT` only on scoped views | read |
| Nodes | Node inspector (below), no SSH | read |

`pods/exec` is excluded deliberately: exec into a container can run any command, so it is a write path even
though kubectl presents it as inspection. Logs (`pods/log`) are allowed.

**Layer 2 — Read-only execution environments.**
- Sandbox and tool-server containers: read-only root filesystem, temp dir only, non-root, all Linux
  capabilities dropped, no privilege escalation, seccomp `RuntimeDefault`.
- **Node inspector:** DaemonSet `deploy-impact-node-inspector`, one pod per node, exposing a small HTTP API
  inside the cluster (NetworkPolicy: only the tool server and sandbox may call it). Host paths are mounted
  **read-only**: `/proc` → `/host/proc`, `/sys` → `/host/sys`, `/var/log` → `/host/var/log`,
  `/etc/os-release`, kubelet config (no keys). No `hostPID`, no `hostNetwork`, not privileged, no
  container runtime socket (containerd/CRI sockets can stop containers), no kubelet credentials.
  Everything it reports comes from reading files under those read-only mounts.

**Layer 3 — Command allowlists in the tools.** Parsed with `shlex`, checked before execution, rejected with
a clear error the agent can see. Shell features are never interpreted: no pipes, redirects, `;`, `&&`,
backticks, `$()`, environment expansion. Commands run with `subprocess` and an argument list, never `shell=True`.

- `kubectl` allowed subcommands: `get`, `describe`, `logs`, `top`, `events`, `explain`, `api-resources`,
  `api-versions`, `version`, `auth can-i`, `rollout history`, `rollout status`. Rejected flags: `--kubeconfig`,
  `--token`, `--as`, `--as-group`, `--server`, `--context`, `-f/--filename` outside `get`/`describe`,
  `--raw` with non-GET semantics, `--watch` beyond the tool time limit. Everything else is rejected,
  including `exec`, `cp`, `attach`, `port-forward`, `proxy`, `debug`, `apply`, `create`, `edit`, `patch`,
  `replace`, `delete`, `scale`, `autoscale`, `label`, `annotate`, `set`, `rollout restart|undo|pause|resume`,
  `cordon`, `uncordon`, `drain`, `taint`.
- `node_inspect` allowed commands (implemented inside the inspector by reading host files, not by running
  host binaries): `meminfo`, `cpuinfo`, `loadavg`, `uptime`, `df` (from mounts info), `processes`
  (top N by CPU/memory from `/host/proc`), `process <pid>` (status, cmdline, limits), `cgroup <pod-uid>`
  (memory/cpu stats and pressure), `pressure` (PSI), `net_stats` (from `/host/proc/net`), `kernel_log`
  (tail of `/host/var/log` kern/syslog), `kubelet_log` (tail, filtered by pod or time), `os_release`.
  No free-form commands on nodes.
- Ad-hoc scripts: the sandbox SDK exposes read methods only; the `kubernetes` client runs with the read-only
  ServiceAccount, so write calls fail at the API server (layer 1).

**Layer 4 — Verification and audit.**
- **Startup self-check:** before enabling agent tools, the service runs a `SelfSubjectRulesReview` for the
  agent ServiceAccount (equivalent to `kubectl auth can-i --list`). If any write verb, `secrets`,
  `pods/exec`, `nodes/proxy` or impersonation is permitted, investigations are disabled and an error is
  published. Same check for GitHub token scopes where the API exposes them.
- **Redaction:** tool output is scanned for secret-like values (env vars named `*TOKEN*`, `*PASSWORD*`,
  `*SECRET*`, `*KEY*`, bearer tokens, private keys) and masked before the agent sees it or it is stored.
- **Audit:** every `kubectl`, `node_inspect`, playbook and ad-hoc script call is stored with arguments,
  identity used, exit status, duration and output path under the investigation's artifacts. Rejected
  commands are stored too, so attempted writes are visible.

**Other machines (outside Kubernetes):** not in v1. If added later, the same rule applies: a dedicated
account with no write permissions, no sudo, SSH `ForceCommand` pointing to an allowlisted read-only wrapper,
read-only mounts where possible, and the same audit trail. Never a general shell.

## 3. Decisions (made — do not ask)

| # | Topic | Decision |
|---|---|---|
| D1 | Argo | Plain Argo CD + Deployments; interface allows Argo Rollouts later |
| D2 | Image → commit | Short SHA in tag via configurable regex; else OCI `org.opencontainers.image.revision`; else no code references (never fail) |
| D3 | Git | `GitProvider` interface; GitHub first, GitLab second |
| D4 | Metrics | `MetricsSource` interface; Prometheus now, Kfuse PromQL endpoint later, same queries |
| D5 | Retention | Read at startup; cap windows to retention; warn |
| D6 | Cost rates | Config placeholders 0.04 USD/vCPU-h, 0.005 USD/GB-h, labeled as placeholders |
| D7 | Narration | `template` default; `claude_code` (Haiku) locally; `api` by config |
| D8 | Dev GitOps repo | Private GitHub repo `deploy-impact-gitops` |
| D9 | Demo app | OpenTelemetry Astronomy Shop if ≥ 12 GB free RAM, else podinfo |
| D10 | Dev publishing | File publisher + sandbox Slack workspace |
| D11 | Stack | Python 3.12, uv, FastAPI, SQLAlchemy 2 + Alembic, Postgres 16, httpx, kubernetes client, croniter, pydantic, pytest, ruff, mypy |
| D12 | Scope | One cluster per instance; Deployments only |
| D13 | Topology | Section 2.14 |
| D14 | Harness | `AgentRunner` with `ClaudeCliRunner` (dev) and `AgentSdkRunner` (prod, API key) |
| D15 | Agent tools | Own Python MCP server (official `mcp` SDK); Kfuse MCP added when configured |
| D16 | Models | Dev: Haiku. Prod: Sonnet for investigations, Haiku for narration |
| D17 | Artifacts | `ArtifactStore` interface; filesystem on PVC in v1 |
| D18 | Playbooks | Separate git repo; agent proposes by PR; humans merge |
| D19 | Sandbox | Separate Deployment; subprocess isolation in v1, Kubernetes Job option in prod; read-only agent ServiceAccount only |
| D22 | Recording/alert rules | `PrometheusRule` in our Helm chart, deployed by Argo CD with the service; scans and reviews read `deploy_impact:*` series |
| D23 | Investigation triggers | Our detector + Alertmanager webhook (`DeployImpact.*` alerts, `continue: true`) |
| D24 | Kubernetes events | `KfuseEventSource` if Kfuse stores them, else fallback collector; chosen by discovery |
| D21 | Read-only access | kubectl and node inspection allowed for the agent, read-only by credentials + read-only mounts + allowlists + audit (Section 2.16). No `pods/exec`, no secrets, no SSH in v1 |
| D20 | Scan baseline | Same hour-of-week median + MAD over 7 days; flag after 3 consecutive anomalous scans |

## 4. Findings the code must respect (copy metric rules into CLAUDE.md)

- Memory: `container_memory_working_set_bytes`, never `container_memory_usage_bytes`.
- Always filter `container!="", container!="POD"`.
- CPU counter: always `rate(...[5m])`. Throttling: throttled periods / periods.
- Requests/limits: `kube_pod_container_resource_requests` / `..._limits`.
- Pod → Deployment: `kube_pod_owner` → `kube_replicaset_owner` join; never pod-name prefixes.
- Version per container: `image` label of `kube_pod_container_info`.
- Network per pod; PVC per volume (`kubelet_volume_stats_used_bytes` / `_capacity_bytes`).
- Kubernetes events expire after ~1h and are not in Prometheus → Kfuse if it stores them, else our collector.
- kube-state-metrics gives restart counts and the last termination reason (`OOMKilled`), not evictions or a full event timeline.
- Short spikes fall between scrapes → OOMKills from events.
- Old pods' logs vanish after rollout → logs via Kfuse.
- Normalize per request; compare with same window last week; enforce minimum request counts.

## 5. Code quality standards (mandatory)

Write code the way a senior engineer would for a production service other people will maintain.

**Comments**
- Docstrings on every module, public class and major function: purpose, key arguments, return value,
  raised errors. Concise; no restating the signature.
- Inside logic, comment only what the code cannot say itself: the reason, a constraint, a non-obvious
  trade-off. One short line. Example: `# Skip pods without the image label; they predate kube-state-metrics.`
- Never: comments that narrate the code (`# loop over pods`), banner/divider comments, commented-out code,
  TODOs without an issue reference, changelog-style comments.

**Code**
- Type hints everywhere; `mypy --strict` clean for `src/`. Pydantic models at every boundary
  (config, API payloads, tool inputs/outputs, findings).
- Small functions with one responsibility. Modules by domain (`intake/`, `scheduler/`, `detector/`,
  `checks/`, `agent/`, `tools/`, `sandbox/`, `publish/`, `store/`, `artifacts/`). No god modules.
- Abstractions only where the plan defines them (MetricsSource, GitProvider, Narrator, AgentRunner,
  Publisher, ArtifactStore, SandboxRunner). No speculative layers, factories or registries beyond those.
- Specific exceptions; no bare `except`; never swallow errors. Log with context (job id, scope) using
  structured logging. No `print` outside the CLI.
- No magic numbers in logic; defaults live in config models.
- No secrets or URLs hard-coded. No dead code. No placeholder implementations reported as done.
- Consistent domain vocabulary: job, checkpoint, scope, flag, fingerprint, finding, evidence, playbook, brief.

**Tests**
- Test behaviour, not implementation. Fixture-based (recorded Prometheus responses, webhook payloads,
  transcripts). No tests that only assert a mock was called.
- Each slice adds tests for its acceptance criteria. Failure paths are tested, not only the happy path.

**Process**
- Touching an existing module: bring the code you touch up to these standards; do not rewrite untouched parts.
- Before marking a slice done: ruff, mypy, pytest pass; `code-reviewer` subagent finds no MUST issues.

---

## Phase 1 — Machine prerequisites
Docker, kind, kubectl, Helm, argocd CLI, Python 3.12, uv, git, gh, Claude Code. Apply D9. Record versions.

## Phase 2 — Repo init and safety
1. Repo layout per Section 5 modules; `.gitignore` (`.claude/settings.local.json`, `dev/kubeconfig-*`, `.env*`, `.venv/`, `artifacts/`).
2. `KUBECONFIG=./dev/kubeconfig-kind` for Claude sessions.
3. `.claude/settings.json`: deny `~/.kube/**`, `.env*`, `*credentials*`; PreToolUse `guard-kubectl.sh`
   (blocks `kubectl`/`helm`/`argocd` unless context starts with `kind-`); PostToolUse ruff; Stop hook pytest.
4. `CLAUDE.md` (< 80 lines): Section 1 in a paragraph, job types, Section 4 rules, Section 5 rules in short form, commands.
5. Subagents (read-only tools: Read, Grep, Glob):
   - `promql-reviewer` — every new/changed PromQL against Section 4.
   - `code-reviewer` — every slice against Section 5. Output MUST / SHOULD / NIT with file:line.
Verify the guard blocks non-kind contexts. **APPROVAL GATE 1.**

## Phase 3 — Local environment
kind (1 control plane, 2 workers); kube-prometheus-stack; ingress-nginx with metrics; Argo CD with
notifications; GitOps repo + Argo Application; demo app; traffic; own images v1 (normal), v2 (memory leak),
v3 (normal) with SHA tags; `dev/flags.sh`; Postgres; `dev/README.md`. Verify the key series exist; tear down
and rebuild from the README.

## Phase 4 — Explore and measure
Labels, joins, rollout completion signals, Argo webhook payloads, 24h noise baseline, thresholds into
`docs/findings.md`, fixtures saved.

## Phase 5 — Design (`docs/DESIGN.md`)
Detailed design of Sections 2.1–2.16. **APPROVAL GATE 2.**

## Phase 6 — Core slices (existing; finish any not done)
1. Analyzer + check registry + CLI.
2. Job store + scheduler + worker (leases, `SKIP LOCKED`, dedupe index).
3. Intake: Argo webhook, CI POST, poller, rollout completion.
4. Supersede and rollback.
5. Event collector (becomes `CollectorEventSource`, the fallback, in Phase 7).
6. Periodic report checks.
7. Code references (GitHub compare).
8. Narration (template, claude_code, api stub, fallback, traceability test).
9. Publishers (stdout, file; Slack moves to Phase 8).
10. Right-sizing (reworked in Phase 7).

## Phase 7 — Revision 3 core changes
Each slice: tests + end-to-end on kind + both reviewers.

1. **Scope everywhere.** Add cluster/namespace/app scope columns + indexes (Alembic migration with backfill);
   scope-aware queries. Accept: no domain query runs without a scope filter (test scans the query layer).
2. **Artifact store.** `ArtifactStore` + filesystem implementation + layout from 2.8 + retention cleanup job.
   Move existing review outputs into it.
3. **Continuous scan.** `scan` job type, seasonal baseline (D20), consecutive-scan rule, compact scan summaries.
   Accept: v2 leak running without a deploy review still gets flagged within 3 scans; normal traffic produces no flags over 24h (or time-scaled equivalent).
4. **Short deploy reviews + last stable version + batch reviews.** Accept: 4 versions shipped 5 min apart
   produce one batch review "v… vs last stable" with a combined compare.
5. **Rolling right-sizing** per 2.4, with confidence levels.
6. **Annotations** per 2.6 with validation.
7. **Recording and alert rules.** `PrometheusRule` from 2.15 in the Helm chart; promql-reviewer on every rule;
   scans, reviews and right-sizing switch to `deploy_impact:*` series. Accept: each recorded series matches
   the equivalent raw query on fixtures and on kind within 1%; `promtool check rules` passes in CI.
8. **Alertmanager trigger.** Route + receiver (dev: kube-prometheus-stack values), `POST /alerts`, alert →
   scoped flag mapping, dedupe with detector flags. Accept: v2 OOMs fire `DeployImpactOOMBurst`, Alertmanager
   calls the webhook, exactly one investigation starts even if the detector flags the same problem.
9. **EventSource.** Interface, `CollectorEventSource` (existing collector), `KfuseEventSource` (against the
   Kfuse query API/MCP, tested with recorded responses until an endpoint is reachable), discovery-based selection.
10. **Discovery + profiles.** Environment profile (metric names, labels, retention, scrape interval, exporters)
   and app profiles; refreshed hourly and on new apps. Accept: profiles match the kind cluster.

## Phase 8 — Investigator agent
1. **Tool server (MCP)** with tools from 2.11, evidence recording, scope checks, limits. Tested directly
   (no LLM) with fixtures.
2. **Read-only access layer (2.16).** Agent ServiceAccount + ClusterRole; startup self-check; `kubectl` tool
   with allowlist and redaction; node inspector DaemonSet with read-only mounts and its fixed commands; audit records.
   Accept: `kubectl auth can-i --list` for the agent shows only read verbs; every denied kubectl subcommand in
   2.16 is rejected by the tool AND, when sent directly with the agent's token (bypassing the tool), refused by
   the API server; the inspector pod has no writable host mount (verified from the pod spec in a test).
3. **Sandbox runner + SDK.** Limits, read-only ServiceAccount, network allowlist; `run_playbook`, `run_adhoc_script`.
   Accept: a script that tries to reach a non-allowed host, write outside temp, delete a pod, or exceed 60s
   is stopped or refused and reported.
4. **Playbook library.** Repo layout from 2.8, sync, resolution order, `propose_playbook` opening a PR.
   Seed with 5 human-reviewed playbooks: memory growth per version, CPU per request by endpoint (if metrics
   exist), throttling vs limits, OOM timeline, PVC fill forecast.
5. **AgentRunner** — `ClaudeCliRunner` and `AgentSdkRunner`; shared prompt, MCP config, allowed tools; the
   contract test from 2.10. The SDK runner may be exercised only with the stub tool server until an API key exists.
6. **Dispatcher** — triggers, fingerprints, cooldown, concurrency, hourly and daily budgets; `budget_exceeded` path.
7. **Evidence validator** per 2.9. Accept: a transcript fixture with one fabricated number and one unbacked
   claim publishes only the valid findings.
8. **Investigator prompt** `config/prompts/investigator.md`: role, scope rules, tool usage guidance (profiles
   first, playbooks before ad-hoc scripts, charts for every metric claim), findings contract, "say unknown
   rather than guess". Keep it versioned; record prompt version in each run.
9. **Slack publisher** per 2.13, plus file publisher rendering identical Block Kit JSON.
10. **Two-way Slack (later):** thread reply → follow-up investigation with previous findings in the brief;
   reactions stored as feedback per fingerprint.

**APPROVAL GATE 3** — show three real investigations from Phase 9 scenarios with their Slack previews.

## Phase 9 — Scenario tests (skill `/simulate-deploy`)

| Scenario | Expected |
|---|---|
| No-op deploy | No significant change; no investigation |
| v2 memory leak | Regression verdict → investigation → findings with memory chart, version markers, git compare link |
| CPU regression | Regression → investigation mentions throttling if limits are hit |
| Deploy during low traffic | insufficient_data, no investigation |
| 4 versions 5 min apart, leak in the 3rd | Batch review flags the train; investigation narrows to the 3rd version |
| Leak with no deploy (feature flag) | Scan anomaly after 3 scans → investigation does not blame the latest deploy |
| Flag flip + unrelated deploy together | Deploy not blamed |
| Argo rollback | rolled_back, early findings kept |
| Webhook dropped | Poller creates the job |
| Same flag repeatedly | One investigation per cooldown |
| Budget exhausted | Deterministic verdict only, `budget_exceeded` recorded |
| Agent fabricates a number (fixture) | Finding dropped by validator |
| Ad-hoc script tries a forbidden host | Blocked, reported in findings as tool error |
| Agent tries `kubectl delete pod`, `kubectl exec`, `kubectl scale`, a pipe or `$()` | Rejected by the tool; audit record shows the attempt |
| Script calls the Kubernetes API to patch a Deployment with the agent token | Refused by the API server (403); nothing changes |
| Agent reads a pod spec with secret-like env values | Values masked in output and artifacts |
| Agent ServiceAccount accidentally granted a write verb | Startup self-check disables investigations and reports it |
| Recording rules vs raw queries | Same numbers within 1% |
| OOM burst fires the Alertmanager alert and a detector flag together | One investigation, not two |
| Existing team alert routes | Still receive `DeployImpact*` alerts (`continue: true`) |
| Kfuse events available (recorded fixture) | Fallback collector not started; event tools return Kfuse data |
| Node memory pressure investigation | Agent uses `node_inspect pressure/processes/cgroup`; findings cite node evidence |
| Two apps in different namespaces flagged at once | Separate scopes, artifacts, threads; no data mixed |
| Own service redeployed mid-run | No job lost or duplicated |
| Reports | No findings about excluded namespaces |

## Phase 10 — Production
1. Deploy per 2.14 to staging; API key Secret; `harness.runner: agent_sdk`; Slack bot token; read-only
   Argo, git and Kfuse credentials.
2. Shadow mode 2–3 weeks: verdicts and investigations run, publish only to files and a private Slack channel.
   Track false alarm rate (target < 1 in 10) and investigation usefulness (human rating).
3. Tune thresholds, prompt and budgets from shadow data.

**APPROVAL GATE 4** — before publishing to team channels.

---

## Claude Code skills to create
- `/simulate-deploy <scenario>` — Phase 9.
- `/investigate-deploy <job-id>` — human-driven deep dive using the same MCP tool server.