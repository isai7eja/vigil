# deploy-impact (`main`: first reviewed version)

**What it is, in one sentence:** a service in a Kubernetes cluster that checks every deploy automatically:
are the new pods using more CPU or memory per request, slower, or erroring more than the old pods (and than
last week at the same time)? It answers with a verdict and numbers you can check.

> **This branch is behind.** `main` holds the first, reviewed slices: deploy reviews and periodic reports.
> All current work is on **`feature/autonomous-run`**. It adds the continuous scan, flags and dedupe,
> Alertmanager intake, read-only AI investigations, two-way Slack and the daily digest, plus the explainer
> docs (`docs/EXPLAINING-IT.md`, `docs/ARCHITECTURE.md`, `docs/FAILURE-MODES.md`). Nothing reaches
> `main` except by merge.

## What `main` does

```
Argo CD webhook / CI POST /deploys ─► deploy_review job ─► wait for rollout ─► checkpoints (15m, 1h)
                                                                  │
          old-image pods vs new-image pods, per request, + same window last week (PromQL)
                                                                  ▼
             verdict: regression | improvement | no_significant_change | insufficient_data
                                                                  ▼
                    template narrator ─► publishers (stdout, file; Slack/Jira/GitHub off)

cron ─► periodic_report job ─► utilization, growth, storage forecast, restarts/OOM, right-sizing, cost
```

- **Like with like:** pods are matched to their Deployment through the owner chain and to their version
  through the `image` label, never by name prefix. Everything is normalized per request.
- **No guessing:** too little traffic gives `insufficient_data`.
- **Restart-safe:** Postgres is the job queue (leases, `SKIP LOCKED`, a dedupe index), so any pod can restart.
- **Lifecycle:** a newer image → `superseded`; back to the old image → `rolled_back` (results kept).
- **Events:** Kubernetes events (they expire after about 1 h) and OOM kills are collected into Postgres.

Design: [`docs/DESIGN.md`](docs/DESIGN.md). Measurements behind the defaults: [`docs/findings.md`](docs/findings.md).
Plan: [`plan.md`](plan.md).

## Layout on this branch

```
src/deploy_impact/
  intake.py       HTTP API: Argo CD webhook, CI /deploys, job views, manual report runs
  engine.py       job lifecycle: create, dedupe, supersede, roll back, run checkpoints and reports
  analyzer.py     the numbers: old vs new image, thresholds, verdicts, right-sizing
  queries.py      all PromQL (checked against the metric rules in CLAUDE.md)
  metrics.py      Prometheus client          k8s.py        read-only rollout state
  collector.py    Kubernetes events + OOMs   periodic.py   report sections
  narrator.py     template narrator (default) + optional LLM narrators, number-checked
  publishers.py   stdout, file (Slack/Jira/GitHub implemented, off)
  gitrefs.py      image → commit range       store.py      Postgres job store; migrations/
config/           tasks.yaml (thresholds, checkpoints, schedules), kind overrides, narrator prompt
dev/              kind cluster, Helm values, GitOps templates, demo app build, release scripts
tests/            pytest with fixtures from real Prometheus responses
```

## Branches of this repository

| Branch | What is on it |
|---|---|
| `main` | this first reviewed version (protected; changes arrive by merge only) |
| `feature/autonomous-run` | all current code, tests and docs: **start there** |
| `gitops` | rendered manifests that Argo CD deploys to the cluster |
| `demo-src` | the demo app's source, one commit per release (leak / CPU faults for demos) |

## Running it

```bash
uv sync && uv run pytest -q && uv run mypy
export KUBECONFIG=$PWD/dev/kubeconfig-kind            # never the default kubeconfig
uv run deploy-impact check --deployment demo/podinfo --window 1h
uv run deploy-impact report --name daily-namespace-health
uv run deploy-impact serve all                        # api + scheduler + worker + collector + poller
```
