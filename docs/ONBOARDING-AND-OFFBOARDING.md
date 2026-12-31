# Onboarding and offboarding

> With Claude Code in this repo, the skills `onboard-app` and `offboard-app` (`.claude/skills/`) walk through these
> steps: validated annotations via GitOps, checks, and a confirmed purge.

Which apps deploy-impact watches, how a team gets the most out of it, and what happens when an app, a team
or a cluster leaves. The behaviour described here is in the code and covered by tests
(`tests/test_annotations.py`, `tests/test_offboarding.py`).

---

## 1. The default: everything is in (opt-out, not opt-in)

One deploy-impact instance runs per cluster. It watches **every Deployment in every namespace** except the
excluded ones. An *app* is a Deployment, named after it. Pods belong to it through the owner chain
(pod → ReplicaSet → Deployment) and to a version through the container `image` label, never by name prefix.

| Feature | Which apps | How they get in |
|---|---|---|
| **Deploy reviews** | Every Deployment whose image changes **through Argo CD or a CI call** | Argo CD webhook (immediate), CI `POST /deploys`, or the **poller**, which lists *all* Argo Applications every 2 min. The first time the *poller* sees an app, it records the current image without reviewing it. A Deployment changed by hand (`kubectl set image`) with no Argo and no CI call is not reviewed (the scan still watches it). |
| **Continuous scan** | Every Deployment with series in Prometheus (kube-state-metrics + cAdvisor through our recording rules) | Automatically, every 5 min |
| **Our alert rules** (OOM burst, memory forecast, crash loop, …) | Every Deployment | Automatically |
| **Team alerts** | Only alerts labelled `agent="investigate"` | The team adds the label |
| **Investigations** | Every app that isn't opted out, for the triggers in `investigations.triggers` | Automatically |
| **Reports** | The namespaces in each report's `scope` in `tasks.yaml` | Platform config |

What is *not* covered: StatefulSets, DaemonSets, CronJobs and bare pods are not reviewed or scanned. The
agent can still read them during an investigation.

## 2. Who controls what

| Level | Where | Owned by |
|---|---|---|
| Cluster | `config/tasks.yaml`: `defaults.exclude_namespaces` (names or globs like `team-*`), thresholds, schedules, triggers, budgets | platform team |
| Namespace / app | `tasks.yaml`: `deploy_review.overrides` (checkpoints, `min_requests`), `traffic.assign` (how requests are measured), `defaults.namespace_slack_channels` | platform team |
| App | **Annotations on the Deployment** (below) | the app's team, in their own GitOps repo |

The exclusion list is applied the same way everywhere: intake, scan, alerts, the event collector, discovery
and reports.

## 3. Onboarding an app (the team's checklist)

Nothing is required. Without any step, the app is already reviewed and scanned. To get useful messages:

```yaml
# on the Deployment (metadata.annotations); invalid values are logged and ignored, the rest still applies
deploy-impact/owners: "alice,bob"                        # who the message is for
deploy-impact/slack-channel: "#payments-alerts"          # else the namespace default, else the cluster default
deploy-impact/repo: "github.com/org/payments"            # enables "which commits changed" in verdicts
deploy-impact/checkpoints: "15m,1h,6h"                   # optional: longer observation for slow-burn apps
deploy-impact/min-requests: "500"                        # optional: for low-traffic apps
deploy-impact/investigations: "false"                    # optional: verdicts yes, AI investigations no
```

1. **Annotate** as above (owners, channel, repo at least).
2. **Make request metrics available.** Per-request checks (CPU per request, memory per request, latency,
   errors) need traffic data. The default source is ingress-nginx, matched by service name. An app behind
   something else needs a traffic profile in `traffic.assign` (ask the platform team). Without traffic data
   the deploy reviews say `insufficient_data`; they never guess.
3. **Set resource requests and limits.** Right-sizing, throttling, memory forecast and OOM checks read them.
4. **Optional, Argo notifications:** subscribe the Argo Application to `on-sync-succeeded` /
   `on-deployed` for an immediate review. Without it, the poller still finds the deploy within 2 min.
5. **Optional, team alerts:** add the label `agent="investigate"` to the alerts that should start an investigation.
6. **Check it:** within the hour, discovery writes the app's profile. That file is the onboarding record:
   ```
   artifacts/_profiles/<cluster>/<namespace>/<app>/app.json   # containers, images, metrics present,
                                                              # ingress hosts, owners, channel, excluded?
   uv run deploy-impact check --deployment <ns>/<app> --window 1h   # a comparison on demand
   ```

**Apps without HTTP traffic (workers, queue consumers):** deploy reviews will be `insufficient_data`. The scan
still judges throttling, restarts, OOMs and storage, and the memory-forecast and OOM alerts still catch
leaks. They catch them later than a per-request check would.

## 4. Onboarding a cluster (the platform team)

1. Deploy deploy-impact through GitOps (see the `gitops` branch README), with `cluster:` set to a unique name.
2. Load the recording and alert rules (`deploy/rules/`, a PrometheusRule) and check them with
   `deploy-impact verify-rules` (recorded vs raw within 1 %).
3. Route Alertmanager to `POST /alerts`: our alerts always, team alerts by the `agent="investigate"` label.
4. Configure Argo CD Notifications to call `POST /webhooks/argocd`.
5. Set `defaults.exclude_namespaces` for system and platform namespaces.
6. Agent identity: apply `agent-rbac.yaml` and the investigator Deployment. It refuses to run unless its
   self-check shows read-only access.
7. Let it run for 24 h before trusting the thresholds; the noise baseline is measured per hour of day.

---

## 5. Offboarding

### 5.1 "Stop the AI investigations for my app" (keep the verdicts)
Annotate `deploy-impact/investigations: "false"`.
- From then on, flags for the app are **recorded but not dispatched** (outcome `not_enabled`). Deploy reviews,
  scan and reports go on.
- An investigation that is already queued or running finishes. Nothing new starts.

### 5.2 "Stop watching my app"
Annotate `deploy-impact/exclude: "true"`.
- **New deploys** are not reviewed (`excluded`). The **scan** skips the app. **Alerts** for it no longer
  start investigations (outcome `not_enabled`; for an excluded *namespace* it is `excluded`).
- Work already in flight finishes: an active deploy review runs to its last checkpoint, and a queued
  investigation runs. Nothing new starts.
- History stays until its retention ends (5.5).

### 5.3 "Stop watching a whole namespace"
Add it, or a glob such as `team-legacy-*`, to `defaults.exclude_namespaces`. The config hot-reloads, no
restart needed. Same effect as 5.2 for every app in it, plus the event collector stops storing its events
and reports leave it out.

### 5.4 "The app was deleted"
Nothing needs to be done. What happens on its own:

| What | Outcome |
|---|---|
| A deploy review waiting for the rollout | gives up after 1 h → `insufficient_data`, "deployment not found (deleted?)" |
| A deploy review already observing | keeps going to its last checkpoint (early checkpoints may still see the dead pods' data); ends `insufficient_data` when no new-image data is left |
| Scan streaks | stop being updated, pruned after 1 day |
| "Last image seen" (`seen:`) | refreshed on every poller pass while the app exists; pruned 90 days (review retention) after it is gone |
| Slack thread maps, follow-up counters, 👍/👎 votes | pruned after the investigation retention (90 days) |
| Events | pruned after 30 days |
| Artifacts (analysis, evidence, messages) | deleted by retention: scans 30 d, reviews 90 d, investigations 90 d, reports 180 d |
| Job rows (reviews, investigations) | **kept**: they are the app's version and incident history |
| Profile (`app.json`, `notes.md`) | **kept** (not cleaned up yet; see 5.6) |

### 5.5 What is kept, and for how long

| Data | Where | Retention | Setting |
|---|---|---|---|
| Job rows | Postgres `jobs` | no automatic expiry | (none yet) |
| Kubernetes events + OOMs | Postgres `events` | 30 days | collector |
| Scan / review / investigation / report artifacts | artifact store | 30 / 90 / 90 / 180 days | `artifacts.retention_days` |
| Scan streaks, scan slots, discovery slots | Postgres `kv_state` | 1 day | built in |
| Flag cooldowns and hourly counters | Postgres `kv_state` | cooldown + 2 h | `investigations.cooldown_per_fingerprint` |
| Slack event ids | Postgres `kv_state` | 1 day | `slack.event_keep_s` |
| Slack thread maps, votes, "last image seen" | Postgres `kv_state` | with investigations / reviews | `artifacts.retention_days` |
| App profiles | profiles store | until removed | (none yet) |

### 5.6 "Delete everything about this app now" (manual; not automated yet)
There is no purge command yet. To remove an app's data before retention does it, an operator runs the steps
below. They **cannot be undone**: export first if the history matters.
```bash
export KUBECONFIG=./dev/kubeconfig-kind  NS=<namespace>  APP=<deployment>  CLUSTER=<cluster name>
# 1. stop new work first (better: add the annotation in the GitOps manifest; Argo owns the Deployment)
kubectl annotate deploy -n $NS $APP deploy-impact/exclude=true --overwrite
# 2. job rows (reviews, investigations, follow-ups) of the app
kubectl exec -n deploy-impact postgres-0 -- psql -U deploy_impact -d deploy_impact -c \
  "DELETE FROM jobs WHERE cluster='$CLUSTER' AND namespace='$NS' AND (app='$APP' OR deployment='$APP');"
# 3. its events
kubectl exec -n deploy-impact postgres-0 -- psql -U deploy_impact -d deploy_impact -c \
  "DELETE FROM events WHERE cluster='$CLUSTER' AND namespace='$NS' AND deployment='$APP';"
# 4. artifacts and profile (inside the deploy-impact pod: the artifacts PVC)
kubectl exec -n deploy-impact deploy/deploy-impact -c api -- rm -rf \
  /artifacts/$CLUSTER/$NS/$APP /artifacts/_profiles/$CLUSTER/$NS/$APP
```
The remaining kv keys expire on their own (5.5).

### 5.7 Offboarding a cluster
Delete the Argo Application `deploy-impact` (Argo prunes the Deployments, RBAC, rules and NetworkPolicies),
remove the Alertmanager route and the Argo notification webhook, then drop the database and the artifact
volume if the history is not needed.

---

## 6. Known gaps
- No `purge` command (5.6) and no automatic expiry of job rows or app profiles.
- Excluding an app does not cancel its in-flight work; it only stops new work.
- Only Deployments are reviewed and scanned.
- Traffic profiles are platform config, not a team annotation.
