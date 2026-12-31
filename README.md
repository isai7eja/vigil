# deploy-impact

**What it is, in one sentence:** a service in each Kubernetes cluster that notices when a deploy or a slow
drift makes an app worse (more CPU or memory per request, slower, more errors, OOMs, a disk filling up), says
so with numbers you can check, and, if asked, lets an AI agent dig into *why* with read-only tools.
The agent is never trusted with the numbers.

Prometheus, Alertmanager and Kfuse already collect the data and fire alerts. deploy-impact adds what they
don't have: **baselines** (what is normal for this app at this hour), **versions** (old image vs new image)
and **context** (which commits, which events, what changed).

> New here? Read in this order:
> 1. [`docs/EXPLAINING-IT.md`](docs/EXPLAINING-IT.md): the 2-minute and 10-minute explanations, plus the questions people will ask.
> 2. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): components, data flows, state machines, security model, with diagrams.
> 3. [`docs/FAILURE-MODES.md`](docs/FAILURE-MODES.md): where it breaks, how it notices, and what it does then.
> 4. [`docs/ONBOARDING-AND-OFFBOARDING.md`](docs/ONBOARDING-AND-OFFBOARDING.md): which apps it watches, how a team or cluster joins, what happens when one leaves.
> 5. [`docs/DECISIONS-FOR-REVIEW.md`](docs/DECISIONS-FOR-REVIEW.md): every choice made without you, with links to `docs/decisions/`.
> 6. [`docs/TESTING-REPORT.md`](docs/TESTING-REPORT.md): how each piece was tested, automated and live on kind.

## Branches of this repository (github.com/isai7eja/vigil)

| Branch | What is on it | Who writes it | Who reads it |
|---|---|---|---|
| `main` | The reviewed, stable history (first slices). Protected: nothing is pushed straight to it. | merges only | you |
| `feature/autonomous-run` | **All current code**: the service, tests, config, dev tooling and docs. This README. | development | you, CI |
| `gitops` | What the cluster should run: rendered Kubernetes manifests for deploy-impact and the demo app. See its own README. | `dev/release-service.sh`, `dev/deploy-version.sh` | **Argo CD** (it syncs the cluster to this branch) |
| `demo-src` | Source of the demo app (podinfo with switchable leak and CPU burn), one commit per release. See its own README. | `dev/build-demo-images.sh` | the image build; deploy-impact's code-reference lookup (commit ranges) |

The three non-main branches have no history in common. They are three small repos in one GitHub repo, so the
cluster needs only one public URL and no credentials.

## Repository layout (`feature/autonomous-run`)

```
src/deploy_impact/      the service (Python 3.12, one package)
  intake/               HTTP API: Argo CD webhooks, CI deploys, Alertmanager alerts, Slack events, job views
  scheduler/            job engine: create, dedupe, supersede, roll back, run; cron for reports
  detector/             the numbers: deploy review, continuous scan, flags + dedupe, right-sizing
  metrics/              all PromQL (one file, reviewed by the PromQL rules) + Prometheus client
  checks/               periodic report sections (utilization, growth, storage, cost, digest, ...)
  events/               Kubernetes event collector (events expire after about 1h) + Kfuse source
  publish/              narrators (template by default) + publishers (stdout, file; Slack/Jira/GitHub off)
  harness/              investigations: brief → agent run → evidence validation → publish
  tools/                the agent's read-only tools (MCP server), evidence records, findings validator
  sandbox/              runs agent/playbook Python scripts in a locked-down subprocess
  inspector/            node inspector DaemonSet: fixed read-only host commands over HTTP
  slack/                Slack request signing, threads ↔ investigations, replies and reactions
  store/                Postgres job store + migrations
config/                 tasks.yaml (all thresholds and schedules), kind overrides, agent prompt, MCP config
deploy/rules/           Prometheus recording rules (`deploy_impact:*`) and alerts
playbooks/              read-only investigation scripts the agent may run (global/cluster/app scopes)
dev/                    local kind cluster, release scripts, demo app tooling, Slack simulator
tests/                  pytest suite (fixtures from real Prometheus responses)
docs/                   architecture, failure modes, decisions, testing report, progress
plan.md                 the plan this was built from (Rev 3.1)
```

## Running it

```bash
uv sync
uv run pytest -q && uv run mypy && uv run ruff check .        # 314 tests, strict typing, lint

# Local cluster (kind + kube-prometheus-stack + Argo CD), all commands use ./dev/kubeconfig-kind
export KUBECONFIG=$PWD/dev/kubeconfig-kind
dev/release-service.sh              # build image → kind → render manifests → push `gitops` → Argo deploys
dev/deploy-version.sh 2.0.0         # roll the demo app to a leaking version, through GitOps
dev/flags.sh leak on                # or: start a leak without a deploy (runtime flag)

# One-off runs from the laptop (Prometheus port-forward on 19090, NO_PROXY='*')
uv run deploy-impact check --deployment demo/podinfo --window 1h
uv run deploy-impact scan --repeat 3
uv run deploy-impact report --name daily-digest
```

Hard rules for anyone changing it are in [`CLAUDE.md`](CLAUDE.md) (metric rules, "the LLM never computes
numbers", no real Slack/Jira in dev, kubeconfig discipline).
