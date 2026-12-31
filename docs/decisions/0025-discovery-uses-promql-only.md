# 0025. Discovery uses PromQL only

Status: accepted (made autonomously, 2026-12-31)

## Context
No extra RBAC; replayable from fixtures.

## Decision
Ingress hosts from `kube_ingress_path`, scrape interval from `count_over_time(up[10m])`, containers/images and app metrics through the owner-join series.

## Consequences
Apps without kube-state-metrics ingress metrics show no hosts.
