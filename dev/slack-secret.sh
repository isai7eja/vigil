#!/usr/bin/env bash
# Create the Slack signing secret for the kind cluster once, with a random value, outside git.
# The api only accepts Slack events signed with it; without the secret the endpoint answers 503.
# Print it with: dev/slack-secret.sh --print (for dev/slack-sim.py).
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=$PWD/dev/bin:$PATH KUBECONFIG=$PWD/dev/kubeconfig-kind
ns=deploy-impact name=deploy-impact-slack
if ! kubectl get secret -n "$ns" "$name" >/dev/null 2>&1; then
  kubectl create secret generic -n "$ns" "$name" \
    --from-literal=SLACK_SIGNING_SECRET="$(openssl rand -hex 32)" >/dev/null
  kubectl rollout restart -n "$ns" deploy/deploy-impact >/dev/null
  echo "created secret $ns/$name and restarted the api" >&2
fi
if [ "${1:-}" = "--print" ]; then
  kubectl get secret -n "$ns" "$name" -o jsonpath='{.data.SLACK_SIGNING_SECRET}' | base64 -d
fi
