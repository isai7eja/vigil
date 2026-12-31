# 0012. Ingress traffic: backend Service name == Deployment name

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
ingress-nginx labels traffic by Service, not Deployment.

## Decision
Recording rules relabel `exported_service` → `deployment`.

## Consequences
Apps whose Service name differs need a traffic profile with an explicit service (config) until discovery maps Services.
