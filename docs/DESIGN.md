# deploy-impact — design (Phase 5)

> **Historical.** This is the early design (deploy reviews and reports only). For the current system (scan,
> flags, investigations, Slack, identities) read [`ARCHITECTURE.md`](ARCHITECTURE.md) first.

Written from plan.md Section 2 plus the Phase 4 findings (`docs/findings.md`). The code follows this document;
where they differ, the code and `docs/decisions/` win and this file must be updated.

## 1. Processes

| Process | Module | Loop |
|---|---|---|
| `api` | `intake.py` (FastAPI) | `POST /deploys` (CI), `POST /webhooks/argocd`, `GET /jobs[/{id}]`, `POST /reports/{name}/run`, `/healthz`, `/readyz` |
| `scheduler` (+ poller thread) | `engine.materialize_reports`, `service.poller_loop` | every 30s: create due `periodic_report` jobs; every 2 min: list Argo Applications → `deploy_event(source=poller)` |
| `worker` | `engine.run_one` | claim one due job (`FOR UPDATE SKIP LOCKED` + 5 min lease), run, save; idle 5s |
| `collector` | `collector.py` | watch Events + Pods (OOMKilled terminations), resume from stored resourceVersion, prune > 30d |

The worker claims due jobs itself. The scheduler only creates report jobs: one query instead of scheduler→worker
hand-off (decision 0006).

## 2. Database (Postgres 16, Alembic `0001_initial_schema`)

`jobs` — one row per review or report run.

| Column | Notes |
|---|---|
| `id` uuid, `type` (`deploy_review`/`periodic_report`), `state`, `next_run_at`, `attempts`, `error` | |
| `dedupe_key` | deploy: `deploy:{cluster}/{ns}/{deployment}@{new_image}`; report: `report:{cluster}/{name}@{fire_time}` |
| unique partial index `ux_jobs_active_dedupe` | on `dedupe_key` **where state is active** → at most one active job per key, race-safe across intake paths and replicas |
| `spec` JSONB | snapshot of the task spec at creation (checkpoints, min_requests, checks, publish, time_scale) |
| `scope` JSONB, `results` JSONB (list, one entry per checkpoint / run: analysis JSON, text, publish results) | |
| `lease_owner`, `lease_until` | crash recovery: a job whose worker died is re-claimed after the lease |
| deploy fields | `cluster, namespace, deployment, argo_app, old_image, new_image, gitops_revision, old_source_sha, new_source_sha, sync_at, rollout_started_at, rollout_completed_at, checkpoint_index, verdict, source, finished_at` |
| report fields | `report_name, scheduled_for` |

`events` — `uid` PK (k8s Event uid, or `pod-oom/{pod uid}/{container}/{restartCount}`), namespace, kind, name,
deployment (resolved through ownerReferences), reason, type, message, count, first_seen, last_seen.

`kv_state` — `seen:{cluster}/{ns}/{dep}` (last image seen), `schedule:{cluster}/{report}` (last fire time),
`collector:rv:{events|pods}` (resourceVersion).

## 3. State machines

```
deploy_review
  (intake) ──► waiting_for_rollout ──(cluster runs new image, rollout complete)──► observing
                    │  poll 30s; new image never appears within 1h ──► insufficient_data
  observing ──(checkpoint i due)──► analyze ──► i+1 … ──(last checkpoint)──► completed | insufficient_data
  any active ──(another image deployed)──► superseded       (partial results kept)
  any active ──(deployment goes back to old_image)──► rolled_back (results kept; no new review for the rollback)

periodic_report
  scheduled ──► running ──► completed
      ▲            │ error: attempts+1, retry after 60s·2^attempts
      └────────────┘ after 3 retries ──► failed
```

Transition owners: intake (create, supersede, rollback), worker (everything else; it also re-checks the
cluster before each checkpoint and moves to superseded/rolled_back itself if a webhook was missed).

Checkpoint timing: `rollout_completed_at + checkpoint / time_scale`, floored at 3 min when `time_scale > 1`.

## 4. Analyzer

Input: `DeployTarget(namespace, deployment, old_image, new_image, rollout_started_at, rollout_completed_at)`,
checkpoint length, evaluation time.

Windows (all PromQL instant queries evaluated at the window end; averages through subqueries):
- **candidate**: `[completed + warmup(2m), min(completed + checkpoint, now)]`, pods of `new_image` only.
- **baseline**: same length, ending at `rollout_started_at`, pods of `old_image` only.
- **last_week**: candidate shifted by 7d, any image (skipped when no data).

Pod sets are resolved first (owner join + `image` label), then every metric uses `pod=~"^(exact|names)$"`.

Output JSON (`DeployAnalysis.to_dict()`, stored in `jobs.results[].analysis`):
```json
{ "target": {...}, "checkpoint": "1h", "evaluated_at": "...", "window_s": 3480, "min_requests": 2000,
  "verdict": "regression|improvement|no_significant_change|insufficient_data", "publish": true,
  "windows": {"baseline": WindowStats, "candidate": WindowStats, "last_week": WindowStats?},
  "checks": [{"name","metric","unit","baseline","candidate","last_week","change","change_kind","threshold","status","note"}],
  "right_sizing": [{"resource","current_request","current_limit","p95","peak","recommended_request","recommended_limit","replicas","monthly_savings_usd","basis"}],
  "oom_events": [...], "code_changes": {"old_sha","new_sha","range","commits","files","jira_keys","prs"}, "notes": [...] }
```
`WindowStats`: pods, covered_s, requests_total, rps, cpu_cores, cpu_ms_per_request, memory_per_pod_mib,
memory_mib_per_rps, latency_p95_ms, error_rate_pct, throttling_pct, restarts, oom_kills.

### Verdict rules
1. No new-image pods, or baseline/candidate requests < `min_requests` → `insufficient_data` (re-checked next checkpoint; published only at the final one).
2. Per check: relative change (`pct`) or difference (`pp`) vs baseline. `> threshold` → regression,
   unless the same window last week exists and the change vs last week is within threshold (time-of-day effect).
   `< -threshold` → improvement. Memory drops before the 6h checkpoint are neutral (young pods).
3. restarts_oom: regression if OOM terminations (metrics or collector events) or > 1 extra restart.
4. Any regression → `regression`; else any improvement → `improvement`; else `no_significant_change`.
5. 15m checkpoint (early warning): published only if regression and change > 2 × threshold (or OOM).

Thresholds: `max(3 × std-dev, floor)`; floors 10% CPU/memory, 15% latency, +0.5 pp errors, +5 pp throttling.

## 5. Check registry

Deploy checks (analyzer): `cpu_per_request, memory_per_request, latency_p95, error_rate, throttling,
restarts_oom`; extra at final checkpoint: `right_sizing`.
Periodic checks (`PeriodicReporter.check_<name>(ctx) → section`): `utilization_vs_requests, growth_trend,
storage_fill_forecast, restarts_oom, deploy_verdicts_summary, top_waste, right_sizing, cost_waste`.
A section = `{id, title, summary?, columns[{key,title,unit}], rows[]}`; the template narrator renders any section.
Config validation rejects unknown check names.

## 6. Interfaces

| Interface | Implementations |
|---|---|
| `MetricsSource.query(promql, at) → [Sample]` | `PrometheusSource` (Kfuse later, same PromQL), `RecordingSource`, `FixtureSource` |
| `GitProvider.compare(old_sha, new_sha) → {commits, files, url, pr_numbers}` | `GitHubProvider(api=…)` (also Gitea in dev), `LocalGitProvider`; GitLab next |
| `Narrator.narrate(analysis, focus) → markdown` | `TemplateNarrator` (default + fallback), `ClaudeCodeNarrator`, `ApiNarrator` |
| `Publisher.publish(title, text, analysis)` | stdout, file, Slack webhook, Jira comment, GitHub PR comment (last three disabled by default) |
| `ClusterView.deployment(ns, name) → image, old_image, started, completed, complete` | `K8sClusterView` (read-only API) |

D1: a `ClusterView` for Argo Rollouts can be added without touching the engine.

## 7. Config

`config/tasks.yaml` validated by pydantic (`config.py`, unknown keys rejected, errors list every bad field),
hot-reloaded on mtime change; a bad edit keeps the previous config and is logged. A file may start with
`base: other.yaml` (deep merge), used by `config/tasks.kind.yaml` for in-cluster overrides.

## 8. Errors, retries, idempotency

- Prometheus/k8s errors in a deploy checkpoint → same step retried with backoff 30s·2^n (max 1h); never skipped silently.
- Narration failure/timeout (30s)/untraceable number → template text. Code-reference failure → note in result.
- Publisher failure → recorded per publisher in the result; other publishers still run.
- Results are saved **before** publishing (at-least-once publishing: a crash between publish and save can
  publish twice; never zero times).
- Dedupe: partial unique index + `kv_state seen:` image; webhook, CI and poller all call `Engine.deploy_event`.
- Migrations run at every process start under a Postgres advisory lock.
