# Testing report

How this work was tested while you were away: what ran, what it showed, what broke and how it was fixed.
All cluster work was on the local kind cluster `deploy-impact` (`KUBECONFIG=./dev/kubeconfig-kind`). No
Slack, Jira or Confluence was touched. GitHub (`isai7eja/vigil`) was used for code, the GitOps branch and
`git_compare`. Dates are UTC, 2026-12-31.

## 1. Automated checks (every slice)

Every commit passed all four before it was made:

| Check | Command | Result at the last commit (triage + load-spread) |
|---|---|---|
| Lint + format | `uv run ruff check . && uv run ruff format --check .` | clean |
| Types | `uv run mypy` (strict) | `Success: no issues found in 68 source files` |
| Tests | `uv run pytest -q` | **320 passed** (about 15 s) |
| Rules | `dev/ci/check-rules.sh` (promtool in Docker) | `SUCCESS: 25 rules found` |

The tests check behaviour, using recorded fixtures and fakes. None of them call an LLM.

| Suite | Tests | What it proves |
|---|---|---|
| `tests/test_tools.py` | 84 | Agent tools without an LLM. PromQL scope lexer (comments, braces, backticks, recording rules, `=~` refused). Range and points caps. kubectl allowlist, including the reviewer's bypass attempts (`-nX`, `-Aowide`, `-RA`, `logs -pf`, `--profile`, `--cache-dir`, `get -o yaml pods,secrets`, `secrets.v1`, `--namespace kube-system`). Redaction, including cut PEM blocks. Evidence records. Citability. Validator unit and range matching. Fail-closed agent identity. |
| `tests/test_sandbox.py` | 28 | Sandbox refuses: non-allowlisted hosts, wrong ports, writes and reads outside the temp dir (repo files, `/etc/passwd`), directory fds, `fork_exec` (direct, via `subprocess._fork_exec`, re-import), datagrams, bind, chdir, subprocess, os.system, kill, ctypes. CPU and wall limits. stdin closed. Bad `result.json` reported. k8s without an identity fails. Playbook resolution. |
| `tests/test_config_queries.py` | 28 | Config validation, hot reload, generated PromQL follows the metric rules. |
| `tests/test_investigations.py` | 17 | Investigation lifecycle with a scripted agent that calls the real tools: published / no_findings / failed / rejected / budget_exceeded. Retries with backoff. Crashing runner recorded. Claim counts attempts. Concurrency waits don't use an attempt. Publish errors kept. Unknown cost charged at the maximum. MCP server not connected = failure. Block Kit escaping. |
| `tests/test_inspector.py` | 14 | Node inspector commands over a fake host root. Pod spec read-only mounts. Agent ClusterRole is read-only. Self-check catches write verbs, secrets, exec, wildcard subresources and incomplete reviews. `node_inspect` only on the app's nodes and only for the app's pod cgroups. Bounded log tail. |
| `tests/test_engine.py` | 12 | Deploy review job states, leases, crash and restart, concurrent claims. |
| `tests/test_scan_dispatch.py` | 11 | Seasonal scan and streaks; dedupe, cooldown and hourly cap; `/alerts`. |
| `tests/test_slack.py` | 32 | Two-way Slack through the real api: signature refused when wrong, replayed, future, missing, tampered, non-ASCII; 400 for non-objects; 413 for big or chunked bodies; 503 without a secret. A reply → one follow-up answered in the thread with previous findings; Slack retry = duplicate; bots, edits, top-level, unknown threads, other clusters ignored; ≤ 3 per thread; a number only in the question is dropped by the validator; a failed enqueue is retried, a duplicate gives its slot back, a timeline failure after the insert keeps the follow-up; a failed follow-up does not become the thread's latest answer. Reactions: one vote per user, skin tones, remove-without-add, spam cannot grow the timeline, counts reach the next brief. Pruning and config bounds. |
| `tests/test_offboarding.py` | 8 | Namespace globs everywhere and validated; collector follows config reloads; only HTTP 404 means "deleted" (an API outage is retried); alerts for excluded apps/namespaces start nothing; a review of a deleted Deployment gives up; housekeeping prunes what deleted apps leave behind. |
| `tests/test_agent_identity.py` | 6 | In-cluster agent identity: manifest (SA, projected token, no automount, read-only fs, NetworkPolicy), `--selfcheck`, idle without a runtime, no identity → exit 2, kubectl missing → clear error. |
| `tests/test_triggers.py` | 9 | Trigger funnel: severity, memory forecast, opt-in team alerts, info → digest, daily digest report, deduped and resolved alerts on the timeline (cluster-scoped), critical claimed first, rollout hold. |
| other `tests/` | 56 | Analyzer, narrator traceability, periodic reports, scope on every store and artifact query, migrations, annotations, event sources, discovery, recorded live fixtures. |
| `playbooks/*/test_run.py` | 15 | Each seed playbook against a fake SDK, including deployment scoping and the recorded working set. `load-spread`: sidecars counted once, a rollout is not a hot pod, more traffic vs costlier requests compared with last week, too little traffic → `insufficient_data`, PromQL injection through inputs refused. |

## 2. Live checks on kind

### Agent identity (read-only)
- `kubectl auth can-i --list` as `deploy-impact-agent`: only get/list/watch, plus the self-review APIs every user has.
- Writes with the agent token (`--dry-run=server`) were all refused by the API server: delete pod, patch and
  scale deployment, get secrets, annotate, create configmap, exec, nodes/proxy, create token.
- Self-check passes. It **fails** when I added a temporary Role granting `patch deployments`. I deleted the
  grant afterwards.

### Tool server
- Live MCP server against kind: environment profile, PromQL, rollout history, pod status, events, kubectl,
  node inspect and `git_compare` (GitHub) all worked.
- Refused as expected: another namespace, secrets, and the control-plane node (no app pod runs there).

### Node inspector
- The DaemonSet runs on both nodes. `/v1/pressure` returns PSI data. `/v1/sh` is rejected.

### Sandbox (re-run after the hardening)
- An allowed script read real Prometheus data and listed pods with the agent identity.
- In the same run, reading `dev/kubeconfig-agent` and `dev/kubeconfig-kind` was refused. `k8s.list("secrets")`
  was refused.
- The `oom-timeline` playbook ran in the live sandbox and returned both podinfo containers: OOMKilled, about 5
  restarts per hour, limit 268435456 bytes.
- Before the hardening: example.com, writes to /etc, os.remove, subprocess, unscoped PromQL, a CPU loop and
  ctypes were all blocked. A patch with the agent token got 403.

### Playbook PromQL (after the review fixes)
- `oom-timeline` and `cpu-per-request-by-endpoint` were run against live Prometheus. Every query returned data
  scoped to `demo/podinfo`. The CPU playbook gave 3.46 ms per request and 5 endpoints with p95.

### Detection → investigation (memory leak via feature flag)
- At 19:11 I turned the leak flag on with `dev/flags.sh leak on` (ConfigMap, no deploy).
- The scan built streaks for cpu, memory and OOM restarts.
- At 19:25:41 Alertmanager `DeployImpactOOMBurst` was POSTed to `/alerts` and became queued investigation
  `af8d64b0`.
- At 19:30:31 the scan's memory flag was **deduped** against it: one investigation, not two. The cpu flag
  became a separate investigation, `4b8f7f88`.

### Real agent runs (Claude CLI, haiku, MCP tools only)

| Job | Trigger | Turns | Cost | Time | Kept / submitted (at the time) | Kept / submitted (re-checked) |
|---|---|---|---|---|---|---|
| af8d64b0 | OOM burst | 25 | $0.0148 | 59 s | 3 / 6 | 6 / 6 |
| 4b8f7f88 | scan cpu | 30 | $0.0216 | 97 s | 4 / 8 | 7 / 8 |

- Both runs found the **real cause**: the runtime ConfigMap flag `leak=on`, not the v3.1.0 deploy. Evidence
  came from kubectl (the ConfigMap), the entrypoint script read via git, PromQL working set per version, node
  processes (the awk leak loop), a playbook, and two charts per run.
- "Re-checked" means the same submissions run through the current validator, offline:
  `uv run python dev/revalidate-investigations.py af8d64b0 4b8f7f88`.
- The only finding still dropped is correct: "RSS about 100 MiB" for 98.9 MiB is rounding beyond the
  evidence. A pseudo-URL suspected change ("ConfigMap podinfo-flags (out-of-repo)") is also correctly dropped.
- The transcripts and evidence stay local, under `artifacts/kind-deploy-impact/demo/podinfo/investigations/`.
  They are git-ignored and not pushed to the public repo.

### Trigger funnel (release `0.1.0-728af2b`)
- The new `kube-prometheus-stack` values were applied with `helm upgrade`. The live Alertmanager config shows
  the `agent="investigate"` route and `send_resolved: true`.
- `DeployImpactMemoryForecast` is loaded and healthy. It was *pending* on the leak (projection 8.3 GB against a
  256Mi limit). OOMBurst and CrashLoop show severity critical.
- A synthetic team alert, `TeamCheckoutLatencyTest` with `agent=investigate` and `family=latency`, was posted to
  Alertmanager at 20:05:41. It was routed to deploy-impact, accepted and queued as `f9a36163`.
- I resolved it at 20:06:41. Alertmanager sent the resolution at 20:11:11. It was attached to `f9a36163`'s
  timeline as `flag → resolved`.
- The repeating real OOMBurst was deduped and attached to `af8d64b0`'s timeline, and so was its real
  resolution.
- `f9a36163` was then closed as `failed` ("synthetic routing test alert; closed without an agent run"), so no
  budget was spent on it.

### Deploy train (4.0.0 → 4.3.0 via GitOps, about 70 s apart, 20:13–20:17)
- `dev/deploy-version.sh` pushed each version to the `gitops` branch, and Argo CD synced it.
- The result was 3 deploy reviews `superseded` (each before its first checkpoint) and **one `batch_review`**
  covering all four versions, compared with the last stable version, plus a normal review of 4.3.0.
- The batch report lists the four versions and the commits between the last stable version and 4.3.0, with
  their ticket keys. They are read from commit messages only; Jira was not contacted.
- The verdict was `insufficient_data`, and the reason is real: in the 3-minute dev window the rollout halved
  traffic (372 requests against a minimum of 500), and the report says the window is too short to exclude the
  warm-up period.
- Last stable was v1.0.1, because v3.1.0 had run with the leak flag on.

### In-cluster agent identity and daily digest (release `0.1.0-83553a9`)
- The `deploy-impact-investigator` pod runs as SA `deploy-impact-agent`. Its start-up self-check passed
  (namespaces demo and deploy-impact). It then logged that no agent runtime is installed and **did not
  claim** any jobs, so they stayed queued.
- From inside that pod: reading pods in `demo` works. `get secrets`, `patch deployment` and `delete pod`
  each returned **403**.
- `daily-digest` run in-cluster: 4 investigations, agent cost 0.0385 USD, "No low-severity signals".

### Two-way Slack loop (release `0.1.0-fc2e434`, simulated Slack, no real workspace)
- `dev/slack-secret.sh` created a random signing secret in the cluster. Requests from `dev/slack-sim.py` went
  to the **in-cluster api** through a port-forward. The laptop investigator wrote the thread maps into the
  shared Postgres.
- The laptop investigator drained the 2 queued jobs. `99c936d6` (DeployImpactCrashLoop on 4.3.0: OOMKilled
  at the limit, image has the leak baked in) took 26 turns and $0.0193. `71c327ad` (scan anomaly) took 28
  turns and $0.0163. Both were published.
- A signed reply in `99c936d6`'s thread ("is the 4.3.0 working set still growing…") → `follow_up_queued`.
  Follow-up `0ef39baf` ran with the 5 previous findings in its brief (and no asker id). It took 12 turns and
  $0.0085. The answer was posted with `thread_ts` = the root, "Follow-up answer" headline and the question
  quoted. Its findings: the sawtooth is not levelling off (peaks vs post-restart minimums per pod), and
  restart #7 OOMKilled on both pods. The agent itself marked the cause as "not re-verified in this run".
  The validator dropped 1 finding and the summary for an unbacked "64".
- Reactions: 👍 with a skin tone on the answer → recorded. 👎 on the root → recorded. 🎉 → ignored. A second
  user's ✅ → recorded. Feedback for the fingerprint was `{helpful: 2, not_helpful: 1}`, and the timeline
  entries landed on the right jobs. The thread's latest job moved to the follow-up.
- A request signed with the wrong secret → **401**.
- Agent cost of this round: $0.044.

## 3. What broke, and the fix

| Found by | Problem | Fix (with a test) |
|---|---|---|
| First live agent runs | The MCP server status was `failed`. It ran in the empty work dir with a relative config path, so the agent only saw the brief. | `uv run --directory`. The runner now treats any MCP status other than connected as a failed run. Both jobs were re-run successfully. |
| Real runs | The validator over-dropped: timestamps, durations and unit-attached numbers ("256Mi"). | Timestamps and durations are stripped. Numbers are read with their units. |
| Offline re-check | Declared numbers ignored the brief's facts. "135 to 143 MB" lost the unit on 135. | The brief backs declared numbers. Ranges inherit the unit. |
| code-reviewer (16 MUST) | kubectl flag bypasses. Secrets as a later positional. Redaction after truncation. Laundering numbers through notes, ad-hoc scripts and PromQL literals. Unredacted inspector and sandbox output. Missing fail-closed identity. Harness retry and cost gaps. Self-check gaps. cgroup of other tenants. Block Kit injection. Missing docstrings. | All fixed, each with regression tests (see the suites above). |
| PromQL-reviewer (7 MUST) | Playbooks matched pods by namespace only and used the raw working set. A ratio was summed. p95 was unguarded. | Deployment scoping through `deploy_impact:pod_deployment:info`, the recorded working set, traffic-guarded p95, window validation. Verified live. |
| Live sandbox re-check | A relative agent kubeconfig path was not found from the sandbox's temp cwd. | The path is made absolute before the child starts. |
| My own live Slack test | `tasks.local.yaml` inherited the in-cluster MCP config and `/app/playbooks` from `tasks.kind.yaml`, so laptop runs would have started a tool server that does not exist on the laptop. | `tasks.local.yaml` sets `harness.mcp_config` and `investigations.playbooks_root` back to the repo paths. |
| code-reviewer, two-way Slack (3 + 2 MUST, 26 SHOULD) | Unbounded `slack-*` keys, untyped payloads, logs without job id/scope, a magic retention default, missing docstrings. Also: 500s on odd input, no body cap, DB work on the event loop, an event marked seen before it was handled, double-counted votes, quote injection, spec overwrite in the publisher, a failed follow-up becoming the thread's latest answer. | All fixed, with tests (`tests/test_slack.py`, 28). |
| A test that failed about 1 in 35 runs | The validator took numbers from the **whole** brief, including random job UUIDs. A UUID with digits near an invented number made that number pass. | Only the detector's `summary`, `facts` and `links` are citable. All real runs re-validated: same results. Regression test added. |
| code-reviewer + promql-reviewer, offboarding (1 MUST, 13 SHOULD) | Any Kubernetes API error (403, 5xx) read as "deployment deleted", which with the new give-up rule would close every waiting review during an outage. Alert labels, pod hashes and image tags could still back invented numbers. The collector read the exclusion list once. `[`/`]` globs meant different things in Python and PromQL. | Only HTTP 404 means deleted; id-like values are never evidence; the collector asks the live config; namespace patterns are validated. Prompt v4. |
| Writing the offboarding doc | Alerts for an app annotated `exclude` or an excluded namespace still started investigations. A review whose Deployment was deleted polled forever. Namespace globs worked only in reports. `seen:` and vote keys were never pruned. | All fixed (`tests/test_offboarding.py`). |
| promql-reviewer, load-spread (1 MUST, 5 SHOULD) | `sum by (pod, image)` counted a pod with a sidecar twice, so the spread could flag a "hot pod" that was not. Aggregations dropped `namespace`. Traffic was compared with 1 h ago only. Inputs went into PromQL unchecked. No minimum-traffic gate. Pods of two versions during a rollout were compared as one group. | Per-pod sums; a pod's version is its set of images and the spread is taken within the most common one; `namespace` kept; default comparison is the same time last week; names and offset validated; `min_rps` gate → `insufficient_data`. Six tests. |
| My own test of the sandbox | Refusing the `_ctypes` import broke numpy. | `_ctypes` is allowed. `ctypes.dlopen` is still refused by the audit event. |

## 4. Not tested yet
- An Argo rollback *during* an investigation. Rollback during a deploy review was tested live earlier: the job was `rolled_back` and its results were kept.
- A train verdict with enough traffic (it needs a longer window than the 3-minute dev floor at about 7 rps).
- The 24h noise baseline. The cluster has existed for a few hours only.
- The production `AgentSdkRunner`: no API key by design. It refuses with a clear error (tested).
- Inbound events from the real Slack app (replies, reactions). Posting to the real channel works (see section 2); receiving needs the Socket Mode bridge and the app-level `xapp-` token, which is not configured yet. Everything up to the HTTP boundary is tested with signed simulated requests.
- The `load-spread` playbook and prompt v5 on kind: unit tested only, not released yet.
