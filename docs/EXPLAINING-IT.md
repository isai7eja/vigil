# Explaining deploy-impact

Use this page to explain the system to someone else, or to check your own understanding. It starts short
and gets longer. Deeper detail: [`ARCHITECTURE.md`](ARCHITECTURE.md) and [`FAILURE-MODES.md`](FAILURE-MODES.md).

## 30 seconds

> "Every deploy gets a short, automatic before/after check: are the new pods using more CPU or memory per
> request, are they slower, do they error more, than the old pods, and than last week at the same time?
> Separately, every 5 minutes, every app is compared with its own normal for that hour of day, so drifts
> without a deploy are caught too. Anything that looks wrong becomes **one** message per problem, with the
> numbers. If we want, a read-only AI agent then digs into *why*, but it can't change anything, and any
> number it can't prove from a tool result is thrown out before anyone sees it."

## 2 minutes: the five ideas to remember

1. **Compare like with like.** Old-image pods vs new-image pods, per request, in the same window, and the
   same window last week. Raw "after vs before" is useless: traffic changes all day.
2. **Every app has its own normal.** The scan compares an app's value now with the same hour on each of the
   last 7 days (median, plus the spread measured by MAD). It needs 3 bad scans in a row before it says
   anything. No global thresholds to tune per team.
3. **One problem, one message.** A memory leak shows up as a scan anomaly, an OOM alert and a bad deploy
   review. A fingerprint (cluster, namespace, app, problem family) folds them into one investigation and
   one Slack thread. Later signals are added to that thread's timeline.
4. **Code decides, AI explains.** All numbers come from deterministic Python that is tested against real
   Prometheus responses. The AI (optional) only explains, using read-only tools, and every number it writes
   is checked against what those tools actually returned.
5. **Nothing it does can hurt the cluster.** Every identity it uses is read-only, and it checks that at
   start-up (and refuses to run if not). Scripts run in a locked-down sandbox. Agent cost is capped per
   run, per hour and per day.

## 10 minutes: walk through one real example

This happened on the kind cluster (see `TESTING-REPORT.md`):

1. The demo app `podinfo` 3.1.0 is running normally. At 19:11 someone flips a **feature flag**
   (`dev/flags.sh leak on`, a ConfigMap change), and the app starts leaking about 1 MiB every 3 s.
   **No deploy happens**, so a deploy review would never see it.
2. The **continuous scan** (every 5 min) reads `deploy_impact:container_memory_working_set:bytes` and the
   CPU and restart series for every app. podinfo's values are far above its median for this hour, and the
   streaks for memory, CPU and OOM restarts start counting.
3. At 19:25 the pods begin to OOM. Prometheus fires **`DeployImpactOOMBurst`**, Alertmanager posts it to
   `/alerts`, and the **FlagDispatcher** accepts it: investigation `af8d64b0`, family `memory`.
4. At 19:30 the scan's memory streak reaches 3 and a memory flag fires. It has the **same fingerprint**
   (same app, family `memory`) inside the 2 h cooldown, so it is **added to the timeline** of `af8d64b0`
   instead of opening a second investigation. The CPU flag is a different family (the leak loop also burns
   CPU), so it becomes its own investigation, `4b8f7f88`.
5. The investigator checks its identity is read-only (get/list/watch only; `get secrets` → 403), builds a
   **brief** (the flag, the facts the detector measured, links, the playbooks it may run) and starts the
   agent with **only our tools** (no shell, no file access).
6. (Newer agents, prompt v5, first triage: one pod or all of them (the `load-spread` playbook compares
   replicas, and traffic vs last week), more traffic or costlier requests, only this app or the whole
   namespace, and what changed when it started. The findings then say which of these were ruled out.)
   The agent queries working set per version (`promql_query`), checks pods and restarts, reads the
   `podinfo-flags` ConfigMap (`kubectl get`), reads the app's entrypoint at the deployed commit
   (`git_read_file`), lists node processes (`node_inspect`: the awk leak loop), runs a playbook and draws
   two charts. Every result is stored as **evidence** with an id.
7. It submits findings that cite those evidence ids: the cause is the runtime flag `leak=on`, **not** the
   3.1.0 deploy. The **validator** checks each number against the cited evidence (within 1 %,
   unit-aware) and drops what it can't prove. For example, "RSS about 100 MiB" for a measured 98.9 MiB was
   dropped as rounding beyond the evidence. The rest is rendered as a Slack Block Kit message (a file in
   dev). Both runs took 25–30 agent turns, 1–1.5 minutes and about two cents each.
8. Someone replies in the thread: "is it still leaking after the restart?" That reply becomes a
   **follow-up investigation** with the previous findings as context, answered in the same thread. A 👎
   on an answer is remembered, so the next investigation of the same problem knows the last one missed.
   (In dev, Slack is simulated with signed requests from `dev/slack-sim.py`.)

## The questions people will ask, with answers

**"Why not just use Prometheus alerts?"**
Alerts use fixed thresholds and have no idea about versions. They can't say "this deploy made CPU per request
worse by 18 % compared with the previous image at the same traffic". We use alerts as one input, and they're
deduped with our own signals.

**"Why not let the AI look at Grafana and tell us what's wrong?"**
Because when it gets one number wrong, people stop trusting the whole thing. So the AI never computes
or decides. The verdict comes from tested code. The AI only explains, and only with numbers a validator
can trace to a tool result. If the AI is off, budget-capped or broken, the deterministic message still
goes out.

**"Can the AI break production?"**
No write permission exists anywhere in its path. Its Kubernetes identity is get/list/watch only, with no
secrets, no exec and no port-forward, and the investigator checks this at every start and refuses to run
otherwise. kubectl goes through an allowlist with no shell. Its scripts run in a sandbox with no
subprocesses, no file access outside a temp dir, and network only to Prometheus and the API server. It
can only read its own team's namespace.

**"What does it cost?"**
Detection costs nothing extra: PromQL against the Prometheus we already have, a few recording rules, and
one small Postgres. The agent has a per-run cap (turns and USD), at most 2 at a time, at most 6 new
investigations an hour per cluster, and a daily USD cap per cluster. Real test runs on haiku cost
$0.015–$0.022 each.

**"How noisy is it?"**
The first deploy check (15 min) publishes only a clear regression (more than 2× the threshold, or OOMs).
The scan needs 3 bad scans in a row. Low-traffic windows say "insufficient data" instead of guessing.
Low-severity signals go to a daily digest instead of a thread. Honest caveat: the thresholds still need a
24 h noise baseline on real traffic.

**"What if a deploy is followed by three more within minutes?"**
Each review is superseded before it has data, so one **batch review** compares the version before the
train with the version after it.

**"What if it's wrong?"**
Every message links to its evidence (the stored query results) and the analysis JSON, so anyone can
check. A 👎 reaction is fed back. Every decision taken while building it is in `docs/decisions/`, for review.

**"What happens when X is down?"**
Postgres holds all state, so any pod can restart. Prometheus down → retried with backoff, never skipped.
Argo webhook lost → the poller picks it up in 2 min. Slack down → the error is recorded and the other
publishers still run. Details for every case: `FAILURE-MODES.md`.

**"How does it get deployed?"**
The same way as the apps it watches. `dev/release-service.sh` builds the image, renders the manifests
into the `gitops` branch and pushes. Argo CD syncs the cluster to that branch.

## Words you will hear

| Word | Meaning |
|---|---|
| **scope** | cluster → namespace → app; every record, query and tool call carries one |
| **checkpoint** | a point after a rollout when the deploy review measures (default 15 min, 1 h) |
| **verdict** | `regression`, `improvement`, `no_significant_change`, `insufficient_data` |
| **recorded series / recording rule** | a PromQL expression Prometheus pre-computes (`deploy_impact:*`), so everyone uses one definition |
| **median / MAD** | the middle value and the median distance from it; robust against an earlier incident in the history |
| **flag** | "something here is worth looking at": from the scan, a review or an alert |
| **family** | the kind of problem (memory, cpu, latency, errors, storage, ...); used to group flags |
| **fingerprint** | (cluster, namespace, app, family): the identity of one problem |
| **dispatcher** | the single place flags go through: dedupe, cooldown, rate limit, digest |
| **investigation** | one agent run about one fingerprint, as a job with a state |
| **brief** | what the agent is told: the flag, measured facts, links, playbooks, feedback, follow-up question |
| **evidence** | a stored tool result with its numbers; findings must cite evidence ids |
| **validator** | the code that drops any finding or number not backed by evidence |
| **playbook** | a reviewed, read-only analysis script the agent may run (e.g. memory growth per version) |
| **sandbox** | where playbooks and agent scripts run: no subprocess, limited files and network, rlimits |
| **self-check** | at start, the agent identity asks Kubernetes "what can I do?" and refuses to run if any write is allowed |
| **MCP** | the protocol the agent uses to call our tools; it gets nothing else |
| **digest** | the daily list of low-severity signals that didn't deserve a thread |
| **GitOps** | the cluster runs whatever the `gitops` branch says; Argo CD makes it so |

## How to show it live (kind)

```bash
export KUBECONFIG=$PWD/dev/kubeconfig-kind
dev/deploy-version.sh 2.0.0                          # a leaking release, via GitOps → deploy review
dev/flags.sh leak on                                 # a leak without a deploy → scan flag after 3 scans
uv run deploy-impact check --deployment demo/podinfo --window 1h   # one comparison, printed
kubectl exec -n deploy-impact deploy/deploy-impact -c api -- \
  deploy-impact --config /config/tasks.kind.yaml report --name daily-digest
ls artifacts/kind-deploy-impact/demo/podinfo/investigations/*/   # brief, evidence, findings, slack_message.json
dev/flags.sh leak off                                # always switch it off afterwards
```
