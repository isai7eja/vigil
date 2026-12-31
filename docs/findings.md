# Phase 4 findings (kind, podinfo demo)

Measured on the local kind cluster on 2026-12-31. Confidence is **reduced**: the noise baseline ran for
minutes to hours with `time_scale`, not the ≥ 24h the plan asks for (see "Open items").

## Labels and series

| Topic | Finding | Consequence in code |
|---|---|---|
| cAdvisor labels | `namespace`, `pod`, `container`, `node` (and `instance` = kubelet `IP:10250`), `image` | Join on `(namespace, pod)` only |
| Image label format | cAdvisor and `kube_pod_container_info.image` report `docker.io/demo/podinfo:v1.0.0-ad89eda` for a spec of `demo/podinfo:v1.0.0-ad89eda`; `image_spec` has the spec form | `queries.image_regex()` matches with and without the `docker.io/` + `library/` prefix |
| Duplicate series | kube-state-metrics series carry the scrape target's labels (`container="kube-state-metrics"`, `pod=<ksm pod>` on `kube_replicaset_owner`) | Always `max by (...)` the owner/info metrics before joining |
| Pod → Deployment | `kube_pod_owner{owner_kind="ReplicaSet"}` → `label_replace(owner_name→replicaset)` → `kube_replicaset_owner{owner_kind="Deployment"}` works | `queries.pod_deployment()`; verified live (2 pods ↔ podinfo) |
| ingress-nginx | `nginx_ingress_controller_requests` labels: `exported_namespace`, `exported_service`, `ingress`, `status` (the scrape target's own `namespace`/`service` win) | Default traffic profile uses `exported_*` |
| podinfo | `http_requests_total{pod,status}`, `http_request_duration_seconds_bucket{pod,path,status}` per pod | `podinfo` traffic profile is per-pod, so per-version traffic is exact |
| PVC stats | kind's local-path volumes expose no `kubelet_volume_stats_*` | storage_fill_forecast reports "no PVC stats"; unit-tested with synthetic data |
| OOMKilled | No `OOMKilled` Event exists for container OOMs (kubelet only records it in pod status) | Collector also watches Pods and stores each OOMKilled termination as a synthetic event |
| Retention | Prometheus flags API returns `storage.tsdb.retention.time=15d` | D5 check passes; warns otherwise |

## Rollout completion

- Kubernetes: complete when `observedGeneration ≥ generation`, `updatedReplicas == availableReplicas == replicas == spec.replicas`.
  Completion time = `Progressing` condition with reason `NewReplicaSetAvailable`, `lastUpdateTime`.
  Rollout start = creation of the new ReplicaSet (≈ 3s before completion for podinfo with 2 replicas).
- Argo CD: sync `Succeeded` then health `Healthy` ≈ 5–40s later. `on-sync-succeeded` fires first,
  `on-deployed` after health. Both are subscribed; the intake dedupes.
- When a subscription is added to an app that already synced, Argo sends notifications for the current
  revision once (observed). Harmless: it becomes a normal job.
- Argo's default reconciliation is 120s (+jitter); dev sets `timeout.reconciliation: 30s` in `argocd-cm`.

## Bias found during live runs

1. **Young pods use less memory.** No-op deploy v1.0.0 → v1.0.1: memory per pod 26.4 → 20.4 MiB (−23%)
   only because the new pods were minutes old (Go heap still growing). Without handling this every deploy
   would read as a memory "improvement".
   → (a) a 2m warm-up after rollout completion is excluded from the candidate window;
   (b) memory *decreases* are only called an improvement from the 6h checkpoint on. Increases are always
   judged (young pods using *more* memory is a strong signal, e.g. the v2 leak).
2. **Short windows + low traffic.** At ~7 rps, a few-minute dev window has < 2000 requests → `insufficient_data`.
   Kept the production default (2000) and added an override `demo/podinfo: min_requests 500`.
3. **Leak also costs CPU.** v2 (leak) showed CPU/request 0.66 → 5.5 ms (+740%), besides memory 20.9 → 99.9 MiB.

## Noise baseline and thresholds

`deploy-impact noise` (`dev/noise-baseline.sh`) over the only unchanged stretch available so far
(v1.0.0, pods alive 16:40–16:51 UTC, 4m slices, ~7 rps) — **3 slices, includes pod start-up, not representative**:

| Metric | Mean | Std-dev | 3 × std-dev | Floor (plan) | Threshold in config |
|---|---|---|---|---|---|
| CPU per request | 0.757 ms | 11.2% | 33.7% | 10% | 10% (kept, see below) |
| Memory per pod | 24.1 MiB | 14.0% | 42.1% | 10% | 10% (kept) |
| Latency p95 | 4.75 ms | 0.02% | 0.06% | 15% | 15% |
| Error rate | 0.24% | 0.21 pp | 0.62 pp | 0.5 pp | 0.5 pp |

Adjacent-window comparisons once pods were warm were much tighter (CPU/request 0.660–0.698 ms, ±3%).
The spread above comes from the first minutes of the pods' life (heap growth), which the analyzer now
excludes (warm-up) or neutralizes (memory drops before 6h). Thresholds therefore stay at the plan floors
for now. **Rule to apply after a ≥ 24h run:** threshold = max(3 × std-dev per hour-of-day, floor); the
`noise` command prints exactly that.

## Fixtures

- `tests/fixtures/noop_v100_v101.json` — real responses, expected `no_significant_change`.
- `tests/fixtures/leak_v101_v200.json` — real responses, expected `regression` (memory).

## Open items

- Full 24h noise baseline per hour of day (needs the cluster left running; `dev/noise-baseline.sh`).
- Webhook payload fixtures: the intake logs every parsed payload; copy one into `tests/fixtures/` after the next run.
