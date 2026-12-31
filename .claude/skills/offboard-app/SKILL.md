---
name: offboard-app
description: Offboard an app, namespace or cluster from deploy-impact - turn off AI investigations, stop watching an app (exclude annotation), exclude a namespace, or (only with explicit confirmation) purge an app's stored data. Use when asked to opt out, offboard, stop monitoring, exclude, silence, remove or delete an app, service, team or namespace from deploy-impact.
---

# Offboard from deploy-impact

Reference: `docs/ONBOARDING-AND-OFFBOARDING.md` section 5. Pick the **smallest** step that does what the
user wants, and say what keeps running.

## Rules
- Cluster commands only with `KUBECONFIG=./dev/kubeconfig-kind`.
- App annotations go in the app's **GitOps manifest** (Argo CD owns the Deployment); show the diff first.
- **Purging data cannot be undone.** Never run step D without the user confirming the exact app, namespace
  and cluster in this conversation, after you listed what will be deleted.
- In-flight work is not cancelled by A–C: an active review runs to its last checkpoint, a queued
  investigation runs. Tell the user.

## Ask first: which level?
| Level | User intent | Effect |
|---|---|---|
| A | "no AI investigations for my app" | `deploy-impact/investigations: "false"`: verdicts, scan and reports continue; flags recorded, not dispatched |
| B | "stop watching my app" | `deploy-impact/exclude: "true"`: no new deploy reviews, scan skips it, alerts start no investigation |
| C | "stop watching namespace X / team-*" | add the name or `*`/`?` glob to `defaults.exclude_namespaces` in `config/tasks.yaml` (hot-reloads; also stops event collection and report coverage) |
| D | "delete everything about it now" | B, then purge (below) |
| — | "the app was deleted" | nothing to do: reviews give up after 1 h, state expires by retention (doc 5.4) |

## A / B: annotation
1. Confirm `<ns>/<deployment>` exists (`kubectl get deploy -n <ns> <name>`).
2. Validate: `uv run python -c "from deploy_impact.cluster.annotations import parse_annotations as p; print(p({'deploy-impact/exclude': 'true'}).errors)"` → `[]`.
3. Add the annotation to the Deployment's GitOps manifest, show the diff, commit, push.
4. Verify after the next discovery pass: `app.json` shows `"excluded": true` or `"investigations": false`.

## C: namespace
1. Edit `defaults.exclude_namespaces` in `config/tasks.yaml` (DNS-1123 names or `*`/`?` globs only; `[`, `]`,
   `!` are rejected). Validate: `uv run python -c "from deploy_impact.config import load_config; load_config('config/tasks.yaml')"`.
2. Run `uv run pytest -q tests/test_offboarding.py`, then release config as usual (`dev/release-service.sh`).

## D: purge one app (irreversible)
1. Do B first, so nothing new is written while you delete.
2. Show the user what exists: job count
   `kubectl exec -n deploy-impact postgres-0 -- psql -U deploy_impact -d deploy_impact -tc "SELECT count(*) FROM jobs WHERE cluster='$CLUSTER' AND namespace='$NS' AND (app='$APP' OR deployment='$APP');"`,
   event count (same filter on `events` with `deployment='$APP'`), and the artifact and profile directories.
3. Only after explicit confirmation, run the DELETE statements and `rm -rf` of
   `/artifacts/$CLUSTER/$NS/$APP` and `/artifacts/_profiles/$CLUSTER/$NS/$APP` exactly as in doc 5.6.
4. Report what was removed. Remaining kv keys expire on their own.

## Cluster offboarding
Point the user to doc 5.7. Deleting the Argo Application `deploy-impact` is outward-facing and destructive:
do it only on explicit request.
