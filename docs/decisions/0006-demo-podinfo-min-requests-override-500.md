# 0006. demo/podinfo min_requests override 500

Status: accepted (made autonomously, 2026-12-31)

## Context
Dev traffic (~7 rps) is below the production default 2000 per window at short dev windows.

## Decision
`deploy_review.overrides: demo/podinfo: {min_requests: 500}`.

## Consequences
Dev-only setting.
