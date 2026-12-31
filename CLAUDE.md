# deploy-impact

One engine, two modes. **Deploy review** (event-driven): when a new image rolls out, a job wakes at checkpoints
(15m, 1h, 24h, 7d), compares old vs new version traffic-normalized, links code changes, publishes a verdict;
final checkpoint adds right-sizing. **Periodic health report** (cron per scope): utilization vs requests, growth,
storage fill forecast, OOMs/restarts, cost waste, deploy verdicts of the period. A job = task spec + wake-up time;
the worker runs collect → evaluate → narrate → publish. Full plan: `plan.md`. Decisions: `docs/decisions/`.

## Job states
- deploy_review: `waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data`
- periodic_report: `scheduled → running → completed | failed` (failed retries 3x with backoff)
- Dedupe key for deploy_review = (cluster, namespace, deployment, new_image).

## Metric rules (MUST — promql-reviewer enforces these)
- Memory: `container_memory_working_set_bytes`, never `container_memory_usage_bytes`.
- Always filter `container!="", container!="POD"`.
- CPU `container_cpu_usage_seconds_total` is a counter: always `rate(...[5m])`.
- Throttling: `container_cpu_cfs_throttled_periods_total / container_cpu_cfs_periods_total`.
- Requests/limits: `kube_pod_container_resource_requests` / `kube_pod_container_resource_limits`.
- Pod → Deployment: join `kube_pod_owner` → `kube_replicaset_owner`. Never pod-name prefixes.
- Version: `image` label of `kube_pod_container_info`; compare old-image vs new-image pods.
- Network is per pod; PVC via `kubelet_volume_stats_used_bytes` / `_capacity_bytes`.
- k8s events expire ~1h and are not in Prometheus → event collector. OOMKills come from events, not graphs.
- Normalize per request AND compare with the same window last week. Below `min_requests` → `insufficient_data`.

## Hard rules
- The LLM never computes numbers. Analyzer computes; narrator only phrases. Every number in narrated text
  must exist in the analyzer JSON (tested). Template narrator is the default and the fallback.
- No paid LLM API dependency. Never touch Slack/Jira/Confluence for real; dev publishers = stdout + `reports/`.
- Cluster commands only with `KUBECONFIG=./dev/kubeconfig-kind` (hook blocks anything else).

## Commands
- `uv sync` — install; `uv run pytest -q` — tests; `uv run ruff check --fix . && uv run ruff format .`
- `uv run deploy-impact check --deployment NS/NAME --window 1h` — one deploy comparison (JSON + text)
- `uv run deploy-impact report --namespace NS --window 24h` — health report
- `uv run deploy-impact serve api|scheduler|worker|collector` — service processes
- Local cluster: see `dev/README.md` (`dev/up.sh`, `dev/down.sh`)
