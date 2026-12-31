# 0036. Trigger funnel: severity, opt-in team alerts, memory forecast, timelines, rollout hold

Status: accepted (implemented and tested): **please review**

## Context
Planning input: detect → filter/group → route by severity → investigate with context. Start with three
triggers: post-deploy verification, OOMKills and memory forecast. Do not trigger during an active rollout
until its verification window has a result, or for an incident that already has an open thread.

## Decision
- **Severity** on every flag (`critical | warning | info`), taken from the alert's `severity` label (unknown
  → warning). `DeployImpactOOMBurst` and `DeployImpactCrashLoop` are critical. Workers claim critical
  investigations before older warnings (up to 20 due candidates are compared per claim). Info flags never
  start an investigation; they are written to `investigations/_digest/{date}/` for a daily digest.
- **Memory forecast**: new `DeployImpactMemoryForecast` rule, `predict_linear` of the recorded working set over
  6h, projected 4h ahead, against the memory limit (`> 0` guard), `for: 30m`. New trigger `memory_forecast`,
  family memory, so it dedupes with an OOM burst or a scan memory flag on the same app.
- **Opt-in team alerts**: any alert labelled `agent="investigate"` with a `namespace` label (and ideally
  `deployment`) becomes a flag, trigger `alert`. Its family comes from an optional `family` label (default
  availability). A second Alertmanager route with `continue: true` sends them, so team routes are unchanged.
- **Timeline** on each investigation (`spec.timeline`): the first flag, deduped flags (dispatcher
  `on_dedupe`), `held_for_rollout`, and alert resolutions. Alertmanager now has `send_resolved: true`; a
  resolved alert is attached to the newest investigation with the same fingerprint, in the same cluster.
- **Rollout hold**: a non-deploy, non-critical flag for an app whose deploy review has not produced its first
  checkpoint is queued, but due only after that checkpoint. Deploy triggers and critical flags never wait.

## Not done (follow-ups)
Silences for scan flags, SLO burn-rate alerts, HPA at max replicas, node pressure and Pending pods; the digest
report itself (the artifacts are written now); publishing the timeline into the Slack thread.
