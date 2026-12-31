# 0007. Publishing rules for early and insufficient-data verdicts

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
Avoid noisy posts.

## Decision
15m checkpoint publishes only if the change is > 2× threshold; `insufficient_data` is published only at the final checkpoint.

## Consequences
Some real regressions surface 45 min later than possible.
