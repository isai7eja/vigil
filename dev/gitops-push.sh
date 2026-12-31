#!/usr/bin/env bash
# Push dev/gitops to the in-cluster Gitea (port-forward on 13000). Usage: dev/gitops-push.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export KUBECONFIG=$PWD/dev/kubeconfig-kind
PW=$(cat dev/.state/gitea-password)
kubectl -n gitea port-forward svc/gitea-http 13000:3000 >/dev/null 2>&1 & PF=$!
trap 'kill $PF 2>/dev/null' EXIT
for _ in $(seq 20); do curl -s --noproxy '*' -o /dev/null http://127.0.0.1:13000/api/healthz && break; sleep 0.5; done
git -C dev/gitops -c http.proxy= push -q "http://demo:${PW}@127.0.0.1:13000/demo/deploy-impact-gitops.git" main
git -C dev/gitops rev-parse HEAD
