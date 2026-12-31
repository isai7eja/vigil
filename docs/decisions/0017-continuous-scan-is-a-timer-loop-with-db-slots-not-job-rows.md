# 0017. Continuous scan is a timer loop with DB slots, not job rows

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
Plan 2.7 lists a `scan` job type; 288 rows/day per cluster add nothing.

## Decision
Scheduler thread claims `scan-slot:{cluster}:{interval}` in kv_state (exactly one replica scans); summaries go to artifacts; a failed scan releases its slot.

## Consequences
No per-scan row in GET /jobs; use artifacts and logs.
