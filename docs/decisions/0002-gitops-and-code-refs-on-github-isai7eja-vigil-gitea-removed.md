# 0002. GitOps and code refs on GitHub `isai7eja/vigil`, Gitea removed

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
You authorized real GitHub and chose 'Both': code on `main`, Argo watching a separate branch.

## Decision
Branches: `main` (project), `gitops` (Argo CD source, pushed by `dev/gitops-push.sh`), `demo-src` (demo app history used for compare/PR lookups). Gitea was deleted from the cluster.

## Consequences
The repo is public: everything pushed (manifests, demo source) is world-readable. No secrets are pushed; Postgres password is a dev-only literal.
