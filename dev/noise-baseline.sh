#!/usr/bin/env bash
# Phase 4 noise baseline for the demo app. Leave the cluster running unchanged for ≥ 24h, then:
#   dev/noise-baseline.sh 24h 1h     (span, slice)
set -euo pipefail
cd "$(dirname "$0")/.."
export KUBECONFIG=$PWD/dev/kubeconfig-kind
kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 19090:9090 >/dev/null 2>&1 & PF=$!
trap 'kill $PF' EXIT; sleep 2
NO_PROXY='*' uv run deploy-impact noise --deployment demo/podinfo --span "${1:-24h}" --slice "${2:-1h}" --prometheus http://127.0.0.1:19090
