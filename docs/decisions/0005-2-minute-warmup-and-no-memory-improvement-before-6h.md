# 0005. 2-minute warmup and no memory 'improvement' before 6h

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
A no-op deploy read as a memory improvement: young pods hold less memory.

## Decision
Candidate window starts 2m after rollout completion; memory decreases are neutral (`ok`) for windows under 6h.

## Consequences
Real memory improvements show from the 6h checkpoint on (not in default `[15m, 1h]`); the weekly report shows them.
