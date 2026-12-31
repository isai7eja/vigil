# 0003. kind with one worker; host DLP proxy unset for kind nodes

Status: accepted (made autonomously, 2026-12-31)

## Context
The VM is shared with your other containers; nodes inherited the corporate proxy (127.0.0.1:9443) and image pulls failed.

## Decision
1 control-plane + 1 worker. Cluster created with HTTP(S)_PROXY unset; Python clients use `trust_env=False`; local curl/uv use `NO_PROXY='*'`.

## Consequences
No multi-node scheduling tests; anti-affinity is `preferred`. Your docker containers and colima size were not touched.
