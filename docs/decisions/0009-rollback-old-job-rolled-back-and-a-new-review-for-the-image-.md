# 0009. Rollback: old job `rolled_back` and a new review for the image rolled back to

Status: accepted (made autonomously, 2026-12-31)

## Context
Webhook counts varied; behaviour must be deterministic.

## Decision
Always transition the active job to `rolled_back` (results kept) and create a review (`created_after_rollback`) for the new image.

## Consequences
Rollbacks produce a report showing whether going back fixed things.
