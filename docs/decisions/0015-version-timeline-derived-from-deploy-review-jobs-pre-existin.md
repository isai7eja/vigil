# 0015. Version timeline derived from deploy_review jobs; pre-existing version counts as stable

Status: accepted (made autonomously, 2026-12-31)

## Context
Last-stable needs history; a second copy could drift.

## Decision
Timeline from jobs (one per image change). The version running before the first job is stable with unknown runtime.

## Consequences
A regressed version older than the last 50 jobs could be picked as stable (rare).
