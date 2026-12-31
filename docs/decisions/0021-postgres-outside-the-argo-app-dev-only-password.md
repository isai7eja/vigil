# 0021. Postgres outside the Argo app, dev-only password

Status: accepted (made autonomously, 2026-12-31)

## Context
Database lifecycle should not follow app syncs.

## Decision
StatefulSet in `deploy-impact` via `dev/manifests/postgres.yaml`; secret `deploy-impact-db` with a dev-only literal password.

## Consequences
Production: managed Postgres + real secret.
