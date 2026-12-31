# 0001. Demo app: podinfo wrapped in our own image

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
Plan D9 asks for a realistic demo app; the Docker VM (colima, shared) has ~6 GiB, below the 12 GB a microservices demo needs.

## Decision
Use podinfo 6.9.2 wrapped in `demo/podinfo:vX.Y.Z-<sha>` images with built-in faults (memory leak, CPU burn via awk; runtime flags from `/flags` from v3.1.0). Source in `dev/demo-src`, pushed to branch `demo-src`.

## Consequences
One service only, so cross-service effects are not demonstrable. Swap for a bigger demo when a larger machine is available.
