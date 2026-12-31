# 0016. Kfuse events API shape is assumed

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
No Kfuse endpoint reachable.

## Decision
`KfuseEventSource` posts filters to `{kfuse_url}/api/v1/events/query`; parser expects k8s-Event-like JSON. Hand-written fixture. Default `events.source: auto` uses the collector unless Kfuse is configured and returns events.

## Consequences
Must be verified against a real Kfuse before use.
