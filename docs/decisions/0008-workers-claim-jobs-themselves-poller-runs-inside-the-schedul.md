# 0008. Workers claim jobs themselves; poller runs inside the scheduler process

Status: accepted (made autonomously, 2026-12-31)

## Context
Fewer moving parts than a dispatcher queue.

## Decision
`FOR UPDATE SKIP LOCKED` + 5 min leases; the Argo poller thread lives in the scheduler container.

## Consequences
Scales to tens of workers; beyond that a queue may be needed.
