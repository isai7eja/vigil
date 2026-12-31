# 0019. Flags and dispatcher built before Phase 8 jobs

Status: accepted (made autonomously, 2026-12-31)

## Context
Phase 7.8 needs dedupe with detector flags before investigations exist.

## Decision
Fingerprint = sha256(cluster/ns/app/family); families group metrics (OOM alert + memory regression → `memory`). Atomic claim per fingerprint (cooldown 2h) and hourly cap; accepted flags written to artifacts. Phase 8 turns them into investigation jobs.
