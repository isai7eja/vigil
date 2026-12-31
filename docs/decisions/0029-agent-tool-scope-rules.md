# 0029. Agent tools are pinned to the run's namespace; ambiguous escape hatches are refused

Status: accepted (made autonomously, 2026-12-31): **please review**

## Context
Plan 2.11 asks for scope-checked tools and a PromQL tool that "rejects queries without a namespace/app selector
unless cluster-wide is requested". 2.16 allows `-f` for get/describe and `--raw` "with GET semantics".

## Decision
- PromQL: a small lexer finds every vector selector. Each one must carry exactly `namespace="<run namespace>"`
  (no regex, no `!=`). `cluster_wide=true` waives the matcher **only** for metric names with a node-level prefix
  (`node_`, `kube_node_`, `machine_`; config `investigations.cluster_wide_metric_prefixes`). So "cluster-wide"
  cannot read other teams' containers. Anything the lexer cannot classify is rejected.
- kubectl: pinned to the run namespace (`--namespace` added; another `-n` or `-A` refused). `-f/-k` are refused
  for every verb, since the agent has no files and remote manifests would be fetched. `--raw` is refused because
  it bypasses the namespace pin. Watch/follow are refused.
- `node_inspect` only accepts nodes that currently run one of the app's pods.
- `git_compare` / `git_read_file` accept hex SHAs and relative paths without `..` only.
- `kfuse_link` builds `{kfuse_url}/apm/traces|logs?namespace&service&start&end`. That URL shape is an
  **assumption** until a real Kfuse tenant is available.

## Consequences
Stricter than the plan text in three places (-f, --raw, cluster_wide). Each is easy to relax in one function if a
real investigation needs it. Every rejection is audited under `investigations/{job}/audit/`.
