# 0018. dev.time_scale shortens checkpoints and scan baselines, floored at 3 min

Status: accepted (made autonomously, 2026-12-31)

## Context
Seeing 7-day seasonality locally is impossible.

## Decision
Checkpoint delays and last-stable runtime ÷ time_scale (min 3 min); seasonal 'day' = 86400/time_scale (24 min at 60). Right-sizing windows are NOT scaled (confidence stays honest).

## Consequences
Dev scan baselines are minutes apart; real behaviour needs time_scale 1.
