# deploy-impact

Watches Kubernetes deploys and app health; Prometheus/Alertmanager/Kfuse do the heavy lifting, we add baselines,
versions and context. **Continuous scan** (every 5m, `deploy_impact:*` recorded series vs a seasonal median/MAD,
flag after 3 consecutive scans). **Short deploy reviews** (`[15m, 1h]`): new-image vs old-image pods,
traffic-normalized, plus vs the last stable version; **batch reviews** for deploy trains. **Rolling
right-sizing** and **periodic reports**. Flags (scan, review, Alertmanager `POST /alerts`) are deduped by
fingerprint (cluster/ns/app/family) and become investigations (Phase 8, read-only agent). Everything is keyed by
scope cluster → namespace → app. Plan: `plan.md` (Rev 3.1). Progress: `docs/progress.md`. Decisions: `docs/decisions/`.

## Job states
- deploy_review: `waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data`
- batch_review: `observing → completed | superseded`; report: `scheduled → running → completed | failed` (3 retries)
- investigation (Phase 8): `queued → running → published | no_findings | rejected | failed | budget_exceeded`
- Scan is a timer loop with DB slots (decision 0017). Dedupe key deploy_review = (cluster, namespace, deployment, new_image).

## Metric rules (MUST — promql-reviewer enforces these)
- Memory: `container_memory_working_set_bytes`, never `container_memory_usage_bytes`; `max by` container first.
- Always filter `container!="", container!="POD"`. CPU counter: always `rate(...[5m])`.
- Throttling: `throttled_periods / periods` as a ratio of sums, guarded `> 0`. Guard every ratio against 0 traffic.
- Requests/limits: `kube_pod_container_resource_requests` / `_limits`.
- Pod → Deployment: `kube_pod_owner` → `kube_replicaset_owner`. Never pod-name prefixes.
- Version: `image` label of `kube_pod_container_info`; compare old-image vs new-image pods.
- Consumers read `deploy_impact:*` recording rules (`deploy/rules/`); `metrics.series: raw` only for old fixtures.
- Network is per pod; PVC via `kubelet_volume_stats_*` (absent on kind). k8s events expire ~1h → EventSource.
- Normalize per request AND compare with last week. Below `min_requests` → `insufficient_data`.
- Every query carries a scope (namespace selector); every store domain query filters by cluster (tested).

## Hard rules
- The LLM never computes numbers. Analyzer computes; narrator only phrases. Every number in narrated text
  must exist in the analyzer JSON (tested). Template narrator is the default and the fallback.
- No paid LLM API dependency. Never touch Slack/Jira/Confluence for real; ignore company (workspace-ai) hooks.
  Dev publishers = stdout + files.
- Cluster commands only with `KUBECONFIG=./dev/kubeconfig-kind` (hook blocks anything else).
- Commits go to `feature/autonomous-run` (main is guarded); never push to main.

## Code quality (plan Section 5, short form)
- Docstrings on modules/public classes/major functions; comments only for why. No dead or commented-out code.
- No plan/phase/section/decision numbers in code, comments, tests or config; say the reason instead. They belong in docs/.
- Type hints everywhere; `mypy --strict` clean. Pydantic at boundaries. Domain packages under `src/deploy_impact/`.
- Abstractions only where the plan names them. Specific exceptions; never swallow errors; log with job id/scope.
- No magic numbers in logic (config models); no hard-coded secrets/URLs.
- Tests test behaviour with fixtures; failure paths too. A slice is done when ruff, mypy, pytest pass and
  `code-reviewer` + `promql-reviewer` report no MUST.

## Commands
- `uv sync`; `uv run pytest -q`; `uv run mypy`; `uv run ruff check --fix . && uv run ruff format .`
- `uv run deploy-impact check --deployment NS/NAME --window 1h` — one deploy comparison
- `uv run deploy-impact report --name daily-health` — health report
- `uv run deploy-impact scan [--repeat N]` — dry-run scan; `verify-rules` — recorded vs raw within 1%
- `uv run deploy-impact discover --out DIR` — environment + app profiles
- `uv run deploy-impact serve api|scheduler|worker|collector|all`
- `dev/ci/check-rules.sh` (promtool); `dev/release-service.sh` (build, kind load, push gitops → Argo)
- Local cluster: `dev/README.md`; Prometheus port-forward on 19090 for CLI runs (`NO_PROXY='*'`).
