#!/usr/bin/env bash
# Flip demo feature flags at runtime (no deploy): dev/flags.sh leak on|off   dev/flags.sh cpu on|off
# The ConfigMap is outside GitOps on purpose; podinfo ≥ 3.1.0 polls /flags every 10s (volume sync ≤ ~60s).
set -euo pipefail
cd "$(dirname "$0")/.."
export KUBECONFIG=$PWD/dev/kubeconfig-kind
flag=$1; val=$2
case "$flag" in leak|cpu) ;; *) echo "flag must be leak or cpu"; exit 1 ;; esac
case "$val" in on|off) ;; *) echo "value must be on or off"; exit 1 ;; esac
kubectl -n demo get configmap podinfo-flags >/dev/null 2>&1 || kubectl -n demo create configmap podinfo-flags --from-literal=leak=off --from-literal=cpu=off >/dev/null
kubectl -n demo patch configmap podinfo-flags --type merge -p "{\"data\":{\"$flag\":\"$val\"}}" >/dev/null
kubectl -n demo get configmap podinfo-flags -o jsonpath='{.data}'; echo
