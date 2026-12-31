# 0013. App = Deployment name

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
Plan 2.8 says app = Argo Application, else Deployment. Mapping Argo apps to Deployments needs the Argo API.

## Decision
All scopes, fingerprints, artifacts and profiles use the Deployment name; the Argo app is stored separately (`argo_app`, app profile).

## Consequences
Multi-Deployment Argo apps get one scope per Deployment. Revisit with the Argo mapping.
