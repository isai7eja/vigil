---
name: onboard-app
description: Onboard a Kubernetes app (Deployment) to deploy-impact - set its owners, Slack channel, repo and review settings through deploy-impact/* annotations in GitOps, check traffic metrics, and verify the app profile. Use when asked to onboard, add, register or set up an app, service or team for deploy-impact, or to change its channel, owners, checkpoints or min-requests.
---

# Onboard an app to deploy-impact

Every Deployment outside the excluded namespaces is already watched (opt-out model). Onboarding means
giving it the context that makes messages useful. Reference: `docs/ONBOARDING-AND-OFFBOARDING.md` sections 1–3.

## Rules
- Cluster commands only with `KUBECONFIG=./dev/kubeconfig-kind`. Read-only commands, except the GitOps change.
- Annotations belong in the app's **GitOps manifest** (Argo CD owns the Deployment), not `kubectl annotate`.
  In this repo the demo app is `dev/gitops/apps/demo/podinfo.yaml`, pushed with `dev/gitops-push.sh`.
- Ask the user for anything you would otherwise guess: owners, channel, repo.

## Steps
1. **Identify the app**: `<namespace>/<deployment>`. Check it exists and is not excluded:
   `kubectl get deploy -n <ns> <name>`; compare `<ns>` with `defaults.exclude_namespaces` in `config/tasks.yaml`
   (names or `*`/`?` globs). If it is excluded, stop and say so: un-excluding is a platform config change.
2. **Collect values** (ask the user):
   - `deploy-impact/owners`: comma-separated handles
   - `deploy-impact/slack-channel`: `#channel` (lower case)
   - `deploy-impact/repo`: `github.com/org/name`
   - optional: `deploy-impact/checkpoints` (e.g. `15m,1h,6h`, strictly increasing), `deploy-impact/min-requests`
     (for low-traffic apps), `deploy-impact/investigations: "false"` (verdicts only, no AI investigations)
3. **Validate before writing**: run the values through the real parser:
   `uv run python -c "from deploy_impact.cluster.annotations import parse_annotations as p; print(p({...}).errors)"`
   An empty list means valid. Fix any error with the user; never write an invalid value.
4. **Write the annotations** under `metadata.annotations` of the Deployment in its GitOps manifest. Show the
   diff to the user, then commit in the GitOps repo and push (`dev/gitops-push.sh` here).
5. **Traffic metrics**: per-request checks need request data. Check with `promql`-style reasoning:
   the default source is ingress-nginx (`nginx_ingress_controller_requests{exported_namespace, exported_service}`).
   If the app has no ingress traffic, tell the user that a traffic profile in `traffic.assign` is needed
   (platform config), or that its deploy reviews will say `insufficient_data`.
6. **Requests and limits**: confirm the containers set CPU/memory requests and limits (right-sizing,
   throttling, forecast and OOM checks read them). Report missing ones; do not change them.
7. **Verify** (after Argo synced and within the hour for discovery):
   - `artifacts/_profiles/<cluster>/<ns>/<app>/app.json` (or `/artifacts/_profiles/...` in the pod) shows the
     owners, channel and `"excluded": false`
   - optional on-demand comparison: `uv run deploy-impact check --deployment <ns>/<app> --window 1h`
8. **Report** to the user: what was set, what is missing (traffic, limits), and that the poller picks up
   the next deploy within 2 minutes even without an Argo notification subscription.
