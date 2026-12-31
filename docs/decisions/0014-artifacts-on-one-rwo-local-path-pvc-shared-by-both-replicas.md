# 0014. Artifacts on one RWO local-path PVC shared by both replicas

Status: accepted (made autonomously, 2026-12-31)

## Context
Both replicas must see the same artifacts; kind has one worker node.

## Decision
`deploy-impact-artifacts` PVC (2Gi) mounted at `/artifacts`; profiles at `/artifacts/_profiles`.

## Consequences
Production needs RWX or an object store behind `ArtifactStore`.
