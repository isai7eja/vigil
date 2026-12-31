# `gitops` branch: what the cluster runs

**This branch is the desired state of the kind cluster.** Argo CD watches it and makes the cluster
match it: anything committed here gets deployed, and anything deleted here gets pruned. Nobody runs
`kubectl apply` by hand.

The code lives on branch `feature/autonomous-run`. This branch holds only rendered manifests.

## Layout

```
deploy-impact/              Argo Application "deploy-impact" (namespace deploy-impact)
  app.yaml                  Deployment deploy-impact (2 replicas: api, scheduler, worker containers), Deployment
                            event-collector (1 replica), Service, PodDisruptionBudget, artifacts PVC
  investigator.yaml         Deployment deploy-impact-investigator (agent identity) + its NetworkPolicy
  node-inspector.yaml       DaemonSet: read-only host inspector (only the investigator may reach it)
  rbac.yaml                 SA deploy-impact: read-only ClusterRole
  agent-rbac.yaml           SA deploy-impact-agent: read-only ClusterRole, no secrets / exec
  config.yaml               ConfigMap: tasks.yaml, tasks.kind.yaml, narrator prompt
  deploy-impact-rules.yaml  PrometheusRule: deploy_impact:* recording rules + alerts
apps/demo/                  Argo Application "demo-podinfo" (namespace demo)
  podinfo.yaml              the demo app: Deployment (image = the version being "released"), Service,
                            Ingress, PodMonitor
```

## Who writes here (only these scripts, from `feature/autonomous-run`)

| Script | What it commits |
|---|---|
| `dev/release-service.sh` | builds `deploy-impact:0.1.0-<sha>`, loads it into kind, renders `dev/gitops-template/deploy-impact/*` with that tag, commits "deploy-impact <tag>" |
| `dev/deploy-version.sh 2.0.0` | changes the demo image to `demo/podinfo:v2.0.0-<sha>`, commits "deploy podinfo <tag>": **this is a deploy**, so deploy-impact reviews it |
| `dev/gitops-push.sh` | pushes this local repo (`dev/gitops`, branch `main`) to `github.com/isai7eja/vigil` branch `gitops` |

The commit history is the deploy history. `git log` here shows every release of both apps.

## How a commit becomes a running pod

```
commit + push ─► GitHub branch gitops ─► Argo CD polls (30 s in dev) ─► sync ─► new ReplicaSet
                                                         │
                                                         └► Argo Notifications ─► POST deploy-impact /webhooks/argocd
                                                              (on-sync-succeeded, on-deployed)  ─► deploy_review job
```

The demo Application is subscribed to both notifications (`argo-app-demo.yaml` on the code branch). The
deploy-impact Application is not, so deploy-impact does not review itself.

## Deliberately not here
- **Secrets.** The database password secret (`deploy-impact-db`) and the Slack signing secret
  (`deploy-impact-slack`, `dev/slack-secret.sh`) are created directly in the cluster. A public repo must
  never contain them.
- **Feature flags** for the demo (`podinfo-flags` ConfigMap, `dev/flags.sh`). Flipping a flag must *not*
  be a deploy, so it can show the scan catching a problem without a deploy.
