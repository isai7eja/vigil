# 0011. Memory check uses working set per pod

Status: accepted (made autonomously, 2026-12-31)

## Context
Memory does not scale with traffic.

## Decision
Verdict uses MiB per pod; MiB/rps is informational. Scan check `memory_per_request` reads per-pod memory too.

## Consequences
Name `memory_per_request` kept for config compatibility.
