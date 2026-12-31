# 0022. podinfo feature flags via ConfigMap

Status: accepted (made autonomously, 2026-12-31)

## Context
podinfo has no flag service (flagd).

## Decision
ConfigMap `podinfo-flags`, outside GitOps, toggled by `dev/flags.sh leak|cpu on|off`; images ≥ v3.1.0 read `/flags`.

## Consequences
Flag changes are not deploys, which is exactly what the scan scenario needs.
