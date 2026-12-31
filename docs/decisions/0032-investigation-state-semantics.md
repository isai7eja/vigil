# 0032. Investigation job states and budgets

Status: accepted (made autonomously, 2026-12-31)

## Decision
- `rejected`: the agent identity failed the read-only self-check (re-run hourly, and immediately again after a
  failure). The agent never starts.
- `budget_exceeded`: the cluster's daily USD budget is used up (sum of run costs by run start time since UTC
  midnight), or the runner stopped on its per-run budget without submitting. Only the deterministic verdict stands.
- `failed`: the runner errored without a submission. Retried up to 3 times with a new run id each time, then failed.
- Concurrency: checked after claiming. Over `max_concurrent`, the job goes back to `queued` with its lease
  released. The hourly cap stays in the FlagDispatcher.
- `published` vs `no_findings`: at least one finding survived the validator.
- A submission made before a crash still counts (the run id matches). Submissions from earlier runs never do.
