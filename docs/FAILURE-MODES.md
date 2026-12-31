# Where it breaks, and what happens then

Every row below is a way the system can fail or mislead. For each one: how it shows up, what the code does
about it, and how it was tested ("unit" = pytest with fixtures, "live" = seen on the kind cluster; details
in [`TESTING-REPORT.md`](TESTING-REPORT.md)). Part 6 lists what is **not** solved yet.

The general rules behind all of it:
1. **Never guess.** Too little data gives `insufficient_data`, not a verdict.
2. **Never silently skip.** Errors are retried with backoff or stored on the job, and logged with job id and scope.
3. **Fail closed on anything security-related.** A missing secret, a wrong identity or an unknown endpoint
   means refuse.
4. **Postgres is the source of truth.** Any process can die at any moment; the job row says where it was.

---

## 1. Getting the signal in

| What breaks | How it shows | What we do | Tested |
|---|---|---|---|
| Argo CD webhook is lost (network, Argo restart) | no job for a deploy | the scheduler's poller lists Argo Applications every 2 min and calls the same `deploy_event` | unit + live |
| The same deploy is reported 3 times (sync webhook, healthy webhook, poller, CI) | duplicate jobs | dedupe key `(cluster, ns, deployment, new_image)` and a **partial unique index** on active jobs. A race between replicas loses at the database. | unit + live |
| Argo resends notifications when a subscription is added | a burst of old events | treated as a normal deploy event, deduped | live |
| Rollout never finishes (bad image, stuck pods) | job sits in `waiting_for_rollout` | gives up after 1 h → `insufficient_data` | unit |
| The Deployment is deleted while its review waits for the rollout | job would poll forever | gives up after 1 h → `insufficient_data`, "deployment not found (deleted?)" | unit |
| An alert arrives for an excluded namespace or an app annotated `exclude` | an investigation for something we were told to ignore | the dispatcher drops it (`excluded` / `not_enabled`) | unit |
| Several versions shipped minutes apart (deploy train) | each review superseded before it has data | ≥ 2 superseded in a row → one `batch_review` of the whole train | unit + live (4.0.0 → 4.3.0) |
| Someone rolls back | new image disappears | `rolled_back`, partial results kept, no review of the rollback itself | live |
| Kubernetes Events expire (~1 h) before anyone looks | the agent or report finds no events | the collector stores them in Postgres for 30 days | unit + live |
| OOM kills have no Kubernetes Event at all | OOMs invisible | the collector also watches Pods and records each `OOMKilled` termination as a synthetic event | live |
| Collector watch expires (HTTP 410) or the network blips | gap in events | relist on 410 (deduped by uid); otherwise back off and resume from the stored resourceVersion | unit |
| Alertmanager re-sends or resolves an alert | duplicate or stale flags | the same fingerprint inside the cooldown becomes a timeline entry; a resolve is noted on the timeline | live |

## 2. Computing the numbers

| What breaks | How it shows | What we do | Tested |
|---|---|---|---|
| Low traffic | a few requests make huge % swings | below `min_requests` → `insufficient_data`, retried at the next checkpoint and published only at the last | unit + live |
| Young pods use less memory (heap still growing) | every deploy looks like a memory "improvement" | 2 min warm-up excluded; memory *decreases* only count from the 6 h checkpoint | live (v1.0.0 → v1.0.1 no-op) |
| Time of day (traffic peaks) | a deploy at 9 am looks like a regression | also compare with the same window last week; a change that matches last week is not blamed on the deploy | unit |
| Traffic changes during the window | totals move without any code change | everything is per request (CPU ms/request, memory per rps) | unit |
| Pod names collide (`api` vs `api-worker`) | wrong pods counted | pods resolved by owner chain (`kube_pod_owner` → `kube_replicaset_owner`) plus the image label, never by prefix | unit + promql-reviewer |
| Duplicate kube-state-metrics series | doubled values | `max by (...)` on info and owner metrics before every join | unit |
| Ratio with 0 traffic | divide by zero, NaN, "infinite regression" | every ratio guarded (`> 0`), and the result is dropped rather than shown | promql-reviewer |
| Memory metric includes page cache | false leaks | only `container_memory_working_set_bytes`, never `_usage_bytes` | promql-reviewer |
| Recording rules missing or wrong | scan sees nothing, or sees wrong values | `deploy-impact verify-rules` compares recorded vs raw within 1 %; discovery writes which metrics exist to `environment.json`; `dev/ci/check-rules.sh` runs promtool | unit + live |
| Prometheus down, slow or erroring | no data | deploy checkpoint: same step retried, backoff 30 s·2^n up to 1 h, never skipped. Scan: the interval's slot is released, so the next tick (any replica) retries. | unit |
| Scan has no history yet (new app, new cluster) | no baseline | fewer than `min_baseline_samples` (3) same-hour samples → not judged | unit |
| One spike | a page for nothing | a flag needs 3 consecutive anomalous scans **and** a change above the metric's floor | unit + live |
| Thresholds too tight or too loose | false alarms or misses | `max(3 × std-dev, floor)`; `deploy-impact noise` measures std-dev per hour of day. **Still open: the 24 h run** (part 6) | partial |
| PVC metrics absent (kind, some CSI drivers) | storage forecast blank | the report says "no PVC stats" instead of 0 | unit |

## 3. Running jobs

| What breaks | How it shows | What we do | Tested |
|---|---|---|---|
| Worker crashes mid-job | job stuck in `running` | a lease (5 min): another worker re-claims it after expiry | unit |
| Two workers grab the same job | double work | `SELECT … FOR UPDATE SKIP LOCKED` | unit (Postgres) |
| Two scheduler replicas both run the scan | double flags | scan slots in `kv_state` (`kv_claim`), first one wins | unit |
| Crash between publishing and saving | message sent twice | results are saved **before** publishing; at-least-once means a rare duplicate, never a lost message | by design |
| Report fails | missing report | 3 retries with backoff 60 s·2^n, then `failed` with the error stored | unit |
| Bad edit to `tasks.yaml` | everything breaks? | validated on load; a bad hot-reload keeps the previous config and logs every bad field | unit |
| Typo in a Deployment annotation | that app's reviews break? | the invalid value is logged and ignored, the rest applies | unit |
| Git provider down, or a SHA unknown | no "which commits" | the verdict is published without code references, with a note | unit |
| LLM narrator fails, times out or writes a number not in the JSON | wrong or missing text | template narrator text instead (the template is the default anyway) | unit |
| A publisher fails (Slack down) | message missing in one place | error recorded per publisher; the other publishers still run | unit |
| Postgres down | nothing works | processes log and retry every tick; `/readyz` fails, so Kubernetes stops routing to the api. **Not HA in dev** (part 6). | manual |

## 4. The AI investigation

| What breaks | How it shows | What we do | Tested |
|---|---|---|---|
| Flag storm (one leak triggers scan, alert and review) | 3 investigations, 3 Slack threads | one fingerprint per (app, family); cooldown 2 h; later signals become timeline entries | unit + live |
| Many apps break at once | runaway cost | `max_per_hour` 6 per cluster, `max_concurrent` 2, a daily USD cap per cluster, per-run turn and USD caps; severity order when claiming | unit |
| A run times out or crashes before reporting cost | budget undercounted | charged the per-run maximum | unit |
| Worker dies during an agent run | job stuck | the claim counted as an attempt; after 3 → `failed`; requeue waits `retry_backoff_s` | unit |
| **Agent invents a number** | a wrong number in Slack | validator: each finding cites evidence ids from *this* run; each number must match recorded evidence within 1 % (unit-aware); unbacked numbers in the claim text drop the finding | unit + offline re-check of real runs |
| Agent "launders" a number (writes it in a note, a script or a PromQL literal, then cites it) | fabricated but "backed" | notes, ad-hoc scripts and PromQL with arbitrary literals are not citable evidence | unit |
| A person writes a number in a Slack question | the agent cites the human's number as fact | only the detector's `summary`, `facts` and `links` in a brief are citable; the question, feedback and ids are not | unit |
| A random job id in the brief contains digits close to an invented number | the invented number "passes" (found as a flaky test) | ids are never evidence: the allowlist above | unit |
| Agent tries to change the cluster | outage caused by the tool | the identity has no write verbs; the self-check runs at every start (`SelfSubjectRulesReview`) and refuses to run if any write, secret, exec or impersonate permission exists | unit + live (403 on get secrets, patch, delete) |
| Agent identity token expired (laptop: 2 h) | tool calls fail | self-check fails → investigator exits (code 2) or the job is `rejected`; re-create with `dev/agent-kubeconfig.sh` | live |
| No agent runtime installed (no `claude` CLI, no API key) | jobs fail one by one | the investigator idles **without claiming**, so jobs stay `queued` for when a runtime exists | unit + live (in-cluster) |
| Agent reads another team's namespace | data leak across teams | PromQL must carry `namespace="<scope>"`; kubectl pinned to the namespace; "cluster-wide" only for node-level metric prefixes | unit |
| kubectl tricks (`--kubeconfig`, `-n other`, `get secrets` as a later positional, `exec`) | escape the scope | `shlex` split, allowlist of verbs, resources and flags; run as an argument list, never a shell | unit (16 review MUSTs) |
| Agent-written script tries to escape | reads the admin kubeconfig, opens a shell, calls out | `python -I` in an empty temp dir; rlimits; audit-hook guard (no subprocess, no reads outside an allowlist, no directory fds, network only to configured host:port pairs); in the cluster also a read-only root fs and a NetworkPolicy | unit + live |
| Secrets in tool output (env vars, configmaps, logs) | secret shown to the agent or in Slack | redaction of tokens, keys and passwords before storing or returning, and before truncation | unit |
| Prompt injection via logs, events or Slack text | agent "told" to do something | the agent has no write tool to misuse; its output only reaches people through the validator and escaped Block Kit | unit |
| Slack markup injection (`<!channel>`, links) | pings everyone, fake links | all text escaped; URLs must come from evidence | unit |
| MCP tool server fails to start | the agent runs blind on the brief | any MCP status other than connected → run failed (it was seen once, live) | live |
| Node inspector unreachable | no host-level data | the tool returns an error to the agent; it continues with other tools | unit |
| The agent finds nothing | empty message | `no_findings`: the deterministic verdict still stands | unit |

## 5. Two-way Slack

| What breaks | How it shows | What we do | Tested |
|---|---|---|---|
| Forged request to `/slack/events` | fake follow-ups, cost | HMAC-SHA256 v0 signature over the raw body, constant-time compare → 401 | unit |
| Replayed request | the same | older than 300 s → 401 | unit |
| Signing secret not configured | anyone could post | 503 for every request (fail closed) | unit |
| Slack retries the same event | two follow-ups | `slack-event:{event_id}` dedupe | unit |
| Bot replies, edits, top-level chatter | loops, noise | ignored (bot_id, subtype, no thread_ts, threads we did not start) | unit |
| A chatty thread | runaway cost | ≤ 3 follow-ups per thread, question cut to 2000 characters | unit |
| A thread from another cluster's investigation | wrong cluster answers | ignored; each cluster's api answers its own threads | unit |

## 6. Known weak spots (not solved yet)

| Weak spot | Risk | What would fix it |
|---|---|---|
| Thresholds come from minutes of noise data, not a 24 h baseline | false alarms or misses on real traffic | leave the cluster running 24 h, run `dev/noise-baseline.sh`, set the floors per hour of day |
| No agent runtime in the cluster (no API key, no `claude` CLI); kubectl not in the image | investigations only run from a laptop | an API key Secret + `AgentSdkRunner`; add kubectl to the investigator image |
| Real Slack poster not wired | dev only writes files | a `chat.postMessage` publisher with a bot token that records the returned `ts` (the code path exists) |
| Single Postgres, single artifacts PVC (ReadWriteOnce = one node) | node loss = downtime (no data loss with a backed-up volume) | managed Postgres; S3-compatible artifact store (the interface exists) |
| Agent identity option C (separate tools pod over HTTP) not built | the investigator pod holds both the agent runtime and the tool identity | decision 0034, option C, if the security review prefers it |
| Kfuse event API shape is assumed (no endpoint was reachable) | Kfuse source may not parse | test against a real endpoint; the collector is the fallback |
| Redaction is pattern-based | an unusual secret format could pass | keep secrets out of configmaps and env; extend the patterns as found |
| Not yet triggers: silences, SLO burn, HPA maxed, node pressure, Pending pods | those problems are only seen via the scan, if at all | more flag sources into the same dispatcher |
| Publishing is at-least-once | a rare duplicate message after a crash | idempotency keys on the real Slack poster |
