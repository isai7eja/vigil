# 0010. Synthetic OOM events from pod status

Status: accepted (made autonomously, 2026-12-31)

## Context
Kubelet OOM events are not always emitted as Events.

## Decision
The collector also records `OOMKilled` from container lastState terminations.

## Consequences
Counts may double with real `OOMKilling` events; checks count either.
