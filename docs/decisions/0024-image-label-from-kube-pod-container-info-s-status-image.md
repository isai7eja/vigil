# 0024. Image label from kube_pod_container_info's status `image`

Status: accepted (made autonomously, 2026-12-31)

## Context
promql-reviewer: overwriting with `image_spec` risks two image values per container and many-to-many failures.

## Decision
Recording rules join the original `image` label (e.g. `docker.io/demo/podinfo:v3.1.0-d806bf4`).

## Consequences
Image strings in recorded series carry the registry prefix; `image_regex` already matches both forms.
