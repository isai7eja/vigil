# Architecture

This is the map of the whole system: what runs where, what talks to what, how a signal becomes a
message, and why it is built this way. [`FAILURE-MODES.md`](FAILURE-MODES.md) covers what happens when each
part fails. [`EXPLAINING-IT.md`](EXPLAINING-IT.md) is the short version for telling other people.

---

## 1. The idea in three layers

```
            ┌───────────────────────────────────────────────────────────────┐
  Layer 3   │  AI investigation (optional, read-only, budgeted)             │  "why?"
            │  agent + read-only tools → findings → validator → Slack       │
            └───────────────▲───────────────────────────────────────────────┘
                            │ only flags that survive dedupe, cooldown, rate limit
            ┌───────────────┴───────────────────────────────────────────────┐
  Layer 2   │  Detection (deterministic Python, no LLM)                     │  "is it worse?"
            │  deploy review · batch review · continuous scan · reports     │
            └───────────────▲───────────────────────────────────────────────┘
                            │ PromQL over recorded series, k8s API, events
            ┌───────────────┴───────────────────────────────────────────────┐
  Layer 1   │  Existing platform: Prometheus, Alertmanager, Argo CD, Kfuse  │  "raw data"
            └───────────────────────────────────────────────────────────────┘
```

- **Layer 1 is not ours.** We add recording rules (`deploy_impact:*`) and a few alert rules, nothing else.
- **Layer 2 makes every decision that matters.** Every number in every message is computed here, in plain
  Python, from PromQL results, and is tested. If layer 3 is switched off, layer 2 still publishes verdicts.
- **Layer 3 only explains.** The agent can look around (read-only) and propose findings. A deterministic
  validator throws out any number that does not come from a tool result it can check. The agent can't
  change the cluster, and it can't invent a number that reaches a human.

## 2. What runs in the cluster

```mermaid
flowchart LR
  subgraph ns_deploy_impact["namespace deploy-impact"]
    subgraph pod_main["Deployment deploy-impact, 2 replicas (SA deploy-impact, read-only)"]
      api["api<br/>FastAPI :8080"]
      sched["scheduler<br/>cron + scan + Argo poller"]
      worker["worker<br/>runs jobs"]
    end
    coll["Deployment event-collector<br/>events + OOMs"]
    inv["Deployment deploy-impact-investigator<br/>(SA deploy-impact-agent, read-only)"]
    insp["DaemonSet node-inspector<br/>fixed host reads :9102"]
    pg[("Postgres<br/>jobs, events, kv")]
    pvc[("artifacts PVC<br/>analysis, evidence, messages")]
  end
  prom[("Prometheus<br/>+ deploy_impact:* rules")]
  am["Alertmanager"]
  argo["Argo CD<br/>+ Notifications"]
  k8s["Kubernetes API"]
  git["Git (GitHub / Gitea)"]
  slack["Slack (files in dev)"]

  argo -- "webhook: synced / deployed" --> api
  am -- "POST /alerts" --> api
  slack -- "POST /slack/events (signed)" --> api
  api --> pg
  sched --> pg
  sched -- "list Applications (missed webhooks)" --> k8s
  worker --> pg
  worker -- PromQL --> prom
  worker -- rollout state --> k8s
  worker -- commit ranges --> git
  worker --> pvc
  coll -- watch events/pods --> k8s
  coll --> pg
  inv --> pg
  inv -- PromQL --> prom
  inv -- read-only --> k8s
  inv -- GET --> insp
  inv --> pvc
  worker -. publish .-> slack
  inv -. publish .-> slack
```

| Process | Code | What it does | Loop |
|---|---|---|---|
| `api` | `intake/api.py` | Takes in deploy events (Argo CD webhook, CI `POST /deploys`), alerts (`POST /alerts`) and Slack events (`POST /slack/events`). Serves job views and manual report runs. | request driven |
| `scheduler` | `scheduler/engine.py`, `service.py` | Creates due report jobs (cron). Side threads: the continuous scan every 5 min (plus hourly discovery of apps and profiles), and the Argo poller every 2 min, in case a webhook was lost. | timer |
| `worker` | `scheduler/engine.py` | Claims one due job at a time (`FOR UPDATE SKIP LOCKED` + lease) and runs it: deploy review checkpoint, batch review, report. | every 5 s when idle |
| `collector` (own Deployment, 1 replica) | `events/collector.py` | Stores Kubernetes Events (they expire after about 1 h). Records OOMKilled terminations from pod status (the kubelet emits no Event for those). | watch |
| `investigator` | `harness/investigate.py` | Claims queued investigations, checks its own identity is read-only, runs the agent, validates, publishes. | poll 30 s |
| `node-inspector` | `inspector/` | One pod per node, with `/proc`, `/sys` and `/var/log` mounted read-only. Answers a fixed list of GET commands, such as a cgroup's memory stats or `dmesg` OOM lines. It has no shell and no arguments outside its allowlist. | request driven |

All the processes run the same image (`deploy-impact serve <name>` / `investigate`). api, scheduler and
worker are containers of one Deployment with 2 replicas; the collector has its own single-replica Deployment. Postgres holds all
state, so any pod can restart without losing work.

## 3. The four ways something gets noticed

```mermaid
flowchart TB
  A["Argo CD deploy<br/>(webhook / CI / poller)"] --> R["deploy_review job<br/>old image vs new image"]
  R -- "≥ 2 versions superseded fast" --> B["batch_review job<br/>start vs end of the train"]
  S["continuous scan, every 5 min<br/>value vs same hour last 7 days"] --> F
  R -- regression --> F
  B -- regression --> F
  AM["Alertmanager alert<br/>(our rules, opt-in team alerts)"] --> F
  F{{"FlagDispatcher<br/>one dedupe point"}}
  F -- "info severity" --> D["daily digest artifact"]
  F -- "same fingerprint < 2 h" --> T["timeline entry on the open investigation"]
  F -- "over max_per_hour / trigger off" --> X["recorded, not dispatched"]
  F -- accepted --> I["investigation job (queued)"]
  P["cron"] --> Rep["periodic_report job<br/>health, right-sizing, cost, digest"]
```

### 3.1 Deploy review: "did this deploy make it worse?"
1. **Intake.** Argo CD Notifications calls `POST /webhooks/argocd` on sync and on healthy. CI can call
   `POST /deploys`. The scheduler's poller catches anything both missed. All three call one function,
   `Engine.deploy_event`. The dedupe key `(cluster, namespace, deployment, new_image)` plus a partial unique
   index in Postgres makes "one deploy = one job" hold even when all three fire at once.
2. **`waiting_for_rollout`.** The worker polls the Deployment until the new ReplicaSet is fully available.
   If the new image never shows up within 1 h, the job ends as `insufficient_data`.
3. **`observing`.** At each checkpoint (default 15 min and 1 h after rollout, plus a 2 min warm-up that is
   ignored), the analyzer (`detector/review.py`):
   - resolves the exact pods of the old image and the new image: `kube_pod_owner` → `kube_replicaset_owner`
     → Deployment, and the `image` label of `kube_pod_container_info`. It never matches pod-name prefixes.
   - computes per-version window stats: CPU per request, memory per pod, p95 latency, error rate,
     throttling, restarts and OOMs.
   - compares new against old, and against the same window last week (a change that also happened last
     week at this hour is time-of-day, not the deploy).
   - gives a verdict: `regression | improvement | no_significant_change | insufficient_data`.
     The threshold is `max(3 × std-dev, floor)`.
4. **Publish.** The template narrator turns the JSON into text (an LLM narrator is optional and is checked
   number by number). Publishers: stdout and file in dev; Slack, Jira and GitHub exist but are off.
5. **Lifecycle edges.** A newer image → `superseded`. Back to the old image → `rolled_back` (results are
   kept). Below `min_requests` → `insufficient_data` (we don't guess with too little traffic).

### 3.2 Batch review: "a deploy train went out, which one broke it?"
When two or more versions in a row are superseded before their first checkpoint, no single review has
enough data. One `batch_review` compares the version before the train with the version after it, over a
longer window.

### 3.3 Continuous scan: "is it drifting, with or without a deploy?"
Every 5 min, one PromQL query per metric reads the recorded `deploy_impact:*` series for every Deployment in
scope. Each value is compared with the same time of day on each of the last 7 days: the median, and the
MAD scaled ×1.4826 to approximate a standard deviation. The robust z-score must pass 4. A flag fires only
after **3 consecutive** anomalous scans, so a single spike never pages anyone. This catches leaks switched
on by a feature flag, a slow memory climb and traffic-mix changes, none of which come with a deploy.

### 3.4 Alertmanager: "Prometheus already fired"
Our own alert rules (OOM burst, error spike, throttling, PVC full, memory forecast, crash loop) and, if a
team opts in, their alerts are routed to `POST /alerts`. Each becomes a flag. With `send_resolved`, the
resolve is written onto the investigation's timeline.

### 3.5 The FlagDispatcher, the single funnel
A **fingerprint** is `(cluster, namespace, app, problem family)`. A *family* groups signals that are the
same problem: a memory regression from a deploy review, a memory anomaly from the scan and an OOM-burst
alert are all family `memory`, so together they make one investigation, not three. The dispatcher:
- drops triggers that are switched off (`investigations.triggers`),
- dedupes the same fingerprint within `cooldown_per_fingerprint` (2 h). The later signal becomes a
  timeline entry on the open investigation,
- rate-limits to `max_per_hour` (6) per cluster,
- sends `info` severity to the daily digest, never to an investigation.

## 4. An investigation, step by step

```mermaid
sequenceDiagram
  participant Q as Postgres (queue)
  participant H as investigator (harness)
  participant A as agent runtime (Claude CLI / Agent SDK)
  participant T as tool server (MCP, per run)
  participant V as validator
  participant P as publisher
  H->>H: self-check: SelfSubjectRulesReview → any write/secret/exec? → refuse
  H->>Q: claim queued job (severity order, budget, concurrency)
  H->>H: build brief (flag, facts, links, playbooks, feedback, follow-up)
  H->>A: prompt + brief, only our MCP server, no built-in tools
  A->>T: promql_query / get_pod_status / kubectl get / node_inspect / run_playbook ...
  T-->>A: result + evidence_id (evidence stored with its numbers)
  A->>T: submit_findings(claims, numbers, evidence ids)
  H->>V: check every finding against evidence of THIS run
  V-->>H: kept / dropped (with reasons)
  H->>P: Block Kit message (only validated numbers) → file / Slack
  H->>Q: state published | no_findings | failed | budget_exceeded, cost, timeline
```

What keeps it honest and safe:

| Concern | Mechanism | Where |
|---|---|---|
| Agent makes up a number | Each finding must cite evidence ids from this run. Each number must match a recorded tool result within 1 % (unit-aware). Numbers from notes, ad-hoc scripts, PromQL literals and Slack questions are not citable. | `tools/findings.py` |
| Agent changes the cluster | Its identity, SA `deploy-impact-agent`, has get/list/watch only and no secrets. The harness verifies this at start and refuses to run otherwise. kubectl goes through an allowlist with no shell. | `tools/selfcheck.py`, `tools/kubectl.py`, `agent-rbac.yaml` |
| Agent reads another team's data | Each run is pinned to one scope. PromQL must carry `namespace="<scope>"`, and kubectl is pinned to that namespace. | `tools/promql_guard.py`, `tools/toolbox.py` |
| Agent-written code escapes | Scripts run in `python -I` in a temp dir, with rlimits and an audit-hook guard: no subprocess, no reads outside an allowlist, network only to configured endpoints. The pod has a read-only root fs and a NetworkPolicy. | `sandbox/` |
| Cost | Per-run max turns and max USD, `max_concurrent`, a daily USD cap per cluster, and the hourly flag cap. Over budget → `budget_exceeded`, and the deterministic verdict still stands. | `harness/investigate.py` |
| Secrets leak into output | All tool output is redacted (tokens, keys, passwords) before it is stored or shown to the agent. | `tools/kubectl.py`, `tools/toolbox.py` |
| Slack text injection | All user and agent text is escaped in Block Kit. The question in a follow-up is quoted, never executed. | `publish/blockkit.py` |

### 4.1 Two-way Slack
```
published message (ts) ──► kv slack-message:{ch}:{ts} → job       (reactions)
                       └─► kv slack-thread:{ch}:{root} → latest job (replies)

reply in thread ─► POST /slack/events (HMAC v0, ≤ 300 s old) ─► dedupe event_id ─► ≤ 3 per thread
                ─► follow-up investigation (question + previous findings) ─► answer in the same thread
👍 / 👎         ─► feedback:{fingerprint} counts ─► next brief for that problem knows the last answer missed
```
In dev there is no Slack. The file publisher assigns a synthetic `ts`, and `dev/slack-sim.py` sends signed
events the way Slack would. Decision 0038 has the details.

## 5. Where things are stored

| Store | What | Why there |
|---|---|---|
| Postgres `jobs` | every deploy review, batch review, report, investigation: state, spec, results, timeline, cost | restart-safe queue (leases, `SKIP LOCKED`), dedupe by unique index |
| Postgres `events` | Kubernetes events + synthetic OOM events, 30 days | events expire in the API after about 1 h |
| Postgres `kv_state` | scan streaks, seen images, schedules, Slack thread maps, feedback, collector resourceVersion | small keyed state that must survive restarts |
| Artifacts (PVC; S3 later) | `{cluster}/{ns}/{app}/reviews/…/analysis.json`, `investigations/{id}/brief.json, evidence/, transcript.jsonl, findings.json, slack_message.json`, reports, digest | big or append-only files; humans can open them |
| Profiles | `environment.json`, `app.json`, `notes.md` per app | what discovery learned (metrics present, owners, Slack channel), refreshed hourly |

Everything is keyed **cluster → namespace → app**. Every store query filters by cluster, and tests check this.

## 6. State machines

```
deploy_review   waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data
batch_review    observing → completed | superseded
periodic_report scheduled → running → completed | failed (3 retries, backoff 60 s·2^n)
investigation   queued → running → published | no_findings | rejected | failed | budget_exceeded
                (a claim counts as an attempt; after 3 → failed; requeue waits retry_backoff_s)
```

## 7. Identities (who can do what)

| Identity | Used by | Can | Cannot |
|---|---|---|---|
| SA `deploy-impact` | api, scheduler, worker, collector | get/list/watch pods, events, deployments, replicasets, Argo Applications | write anything, read secrets |
| SA `deploy-impact-agent` | investigator pod (projected token, 1 h) | get/list/watch most workload kinds, pod logs, nodes; checked at every start | write, secrets, exec, port-forward, impersonate, create tokens |
| node-inspector | DaemonSet | read host `/proc`, `/sys`, `/var/log` (read-only mounts) | write, run arbitrary commands; only the investigator may reach it (NetworkPolicy) |
| Developer laptop | `dev/kubeconfig-kind` (admin, for setup), `dev/kubeconfig-agent` (agent token, 2 h, for local runs) | | the agent never sees the admin kubeconfig: the sandbox can't read the repo |

Decision 0034 compares three ways of giving the production agent its identity. B, the investigator pod
with its own SA, is implemented. C, a separate tools pod over HTTP, is written up for your review.

## 8. Why it is built this way (the key design choices)

| Choice | Instead of | Because |
|---|---|---|
| Deterministic analyzer computes every number; LLM only phrases or explains | letting the LLM read dashboards and decide | numbers must be reproducible and testable; an LLM misreading a number would destroy trust in the first week |
| Old-image pods vs new-image pods, per request | "before vs after the deploy" totals | traffic changes all day; per-request and same-time-of-day comparisons separate the deploy from the clock |
| Recording rules (`deploy_impact:*`) | raw PromQL everywhere | one definition of "memory per pod" that scan, review and agent all share; cheap queries |
| Median/MAD over the same hour on 7 days, 3 scans in a row | static thresholds | every app has its own normal; MAD is not thrown off by last week's incident |
| One FlagDispatcher with fingerprints | each detector paging on its own | the same leak shows up as scan anomaly, OOM alert and deploy regression; people should get one thread |
| Postgres as queue | Redis, Celery, Kafka | one dependency, transactional dedupe, leases; volumes are tiny |
| Agent behind MCP with our tools only | agent with a shell or kubectl | every tool result becomes evidence the validator can check; no way around the scope |
| Template narrator default | LLM narrator default | no paid API dependency; LLM narration is optional and falls back |
| GitOps branch watched by Argo | `kubectl apply` from scripts | deploying deploy-impact goes the same way as the apps it watches |

## 9. Code map for each flow

| Flow | Start reading at |
|---|---|
| Argo webhook → job | `intake/api.py: argo_webhook` → `scheduler/engine.py: Engine.deploy_event` |
| Checkpoint run | `Engine.run_one` → `_run_deploy` → `detector/review.py: analyze_deploy` → `metrics/queries.py` |
| Scan | `service.py: scan_loop / scan_once` → `detector/scan.py: Scanner.run` → `detector/dispatch.py: FlagDispatcher.submit` |
| Alert → flag | `intake/api.py: alerts` → `detector/flags.py` (family mapping) → dispatcher |
| Investigation | `harness/investigate.py: Investigator.run_once` → `harness/brief.py` → `harness/runner.py` → `tools/server.py` / `tools/toolbox.py` → `tools/findings.py: validate_findings` → `publish/blockkit.py` |
| Slack reply | `intake/api.py: slack_events` → `slack/signature.py: verify` → `slack/threads.py: handle_event` → `harness/investigate.py: enqueue_follow_up` |
| Reports | `scheduler/engine.py: materialize_reports` → `checks/periodic.py: PeriodicReporter.run` |
