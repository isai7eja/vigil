# 0037. Sandbox guard details, fail-closed identity, retry accounting

Status: accepted (implemented after code and PromQL review): **please review**

## Sandbox guard (defence in depth; the hard limits stay RBAC, read-only root fs and NetworkPolicy)
- Reads are allowed only under: the run's temp dir, the interpreter prefixes, our two packages, and a short
  list of system files (CA bundles, resolver files, zoneinfo, fonts, /dev/null, /dev/urandom, the in-cluster
  SA token dir). The repo (with `dev/kubeconfig-kind`, an admin identity) is therefore unreadable.
- The agent kubeconfig is loaded into the SDK's client before the guard is installed, then is unreadable.
  The path is made absolute first (the child runs in its temp dir).
- Opening a directory is refused: without directory fds, `dir_fd=` path escapes are impossible.
- `_posixsubprocess.fork_exec` raises no audit event, so every reference to it is replaced by a refusing stub
  before the script runs, and re-importing that module is refused.
- Network: (ip, port) pairs from the configured URLs only; no bind, no datagrams, no chdir.

## Agent identity fails closed
No configured agent kubeconfig and no in-cluster ServiceAccount means the tool server refuses to start. kubectl
in in-cluster mode runs with `HOME=/nonexistent`, so the user's default kubeconfig can never be used.

## Retries
A claim counts as an attempt (a worker that dies mid-run uses up an attempt; after 3 the job fails). Waiting
for a concurrency slot does not count. A requeued job is due again after `investigations.retry_backoff_s`.
A run without a final cost (timeout, crash) is charged the per-run maximum, so the daily budget holds.
Publish errors are stored on the job; the job keeps its state.
