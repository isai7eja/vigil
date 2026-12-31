#!/usr/bin/env bash
# Port-forwards the laptop investigator needs: Prometheus 19090, Postgres 15432, node inspectors 19102/19103
# (worker / control-plane). Prints the PIDs it started; stop them with `kill <pid>`.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=$PWD/dev/bin:$PATH KUBECONFIG=$PWD/dev/kubeconfig-kind
fwd() { if ! lsof -nP -iTCP:"$2" -sTCP:LISTEN >/dev/null 2>&1; then
          kubectl -n "$1" port-forward "$3" "$2:$4" >/dev/null 2>&1 & echo "$3 -> localhost:$2 pid $!"; fi; }
fwd monitoring 19090 svc/kps-kube-prometheus-stack-prometheus 9090
fwd deploy-impact 15432 pod/postgres-0 5432
for node in deploy-impact-worker deploy-impact-control-plane; do
  pod=$(kubectl -n deploy-impact get pods -l app=deploy-impact-node-inspector --field-selector spec.nodeName=$node -o name)
  port=$([ "$node" = deploy-impact-worker ] && echo 19102 || echo 19103)
  fwd deploy-impact "$port" "$pod" 9102
done
