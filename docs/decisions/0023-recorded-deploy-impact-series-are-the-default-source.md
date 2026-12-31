# 0023. Recorded `deploy_impact:*` series are the default source

Status: accepted (made autonomously, 2026-12-31)

## Context
Plan 7.7: consumers switch to recording rules.

## Decision
`metrics.series: recorded`; per-container recorded series keep `pod`, so exact-pod selection stays. `raw` remains for fixtures recorded before the rules. `verify-rules` compares at the instant of the last rule evaluation (0.0% on kind); comparing averages differs only by sampling phase.

## Consequences
Windows before the rules existed have no recorded data (falls to insufficient_data).
