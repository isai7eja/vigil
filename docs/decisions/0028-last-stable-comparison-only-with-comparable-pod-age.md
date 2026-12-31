# 0028. vs-last-stable escalates a verdict only when pod ages are comparable

Status: accepted (made autonomously, 2026-12-31) — **please review**

## Context
Live on kind, v3.1.0 was reported as a memory regression vs "last stable" v1.0.1 (19.2 → 28.6 MiB). v1.0.1 had
run only ~8 minutes (dev time_scale makes the 1h stability minimum 3 min), so its baseline pods were much younger
than v3.1.0's 24-minute-old pods: the young-pod memory bias of decision 0005.

## Decision
The comparison is still computed and shown, but it changes the verdict (and raises a `deploy_regression` flag)
only if the last stable version ran at least as long as the new version has been running at evaluation time.
Otherwise the report marks it "informational only".

## Consequences
In production (1h minimum runtime, 15m/1h checkpoints) almost every last-stable comparison is comparable. In dev
most are informational.
