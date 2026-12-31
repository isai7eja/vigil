# 0004. Tool binaries in `dev/bin`; k6 runs in-cluster

Status: accepted (made autonomously, 2026-12-31)

## Context
`brew install` stalled on ghcr.io.

## Decision
Downloaded kind and argocd release binaries with checksum verification into `dev/bin` (gitignored). k6 runs as a Deployment in `loadgen` (~7 rps).

## Consequences
Re-download on another machine via `dev/README.md`.
