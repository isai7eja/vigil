#!/usr/bin/env bash
# Write dev/kubeconfig-agent: the kind cluster with the READ-ONLY agent ServiceAccount token (TokenRequest,
# short-lived). Used by the local tool server (ClaudeCliRunner) so the agent never runs as the developer.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=$PWD/dev/bin:$PATH KUBECONFIG=$PWD/dev/kubeconfig-kind
duration=${1:-12h}
server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
ca=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
token=$(kubectl -n deploy-impact create token deploy-impact-agent --duration="$duration")
umask 077
cat > dev/kubeconfig-agent <<EOF
apiVersion: v1
kind: Config
clusters: [{ name: kind-agent, cluster: { server: "$server", certificate-authority-data: "$ca" } }]
users: [{ name: deploy-impact-agent, user: { token: "$token" } }]
contexts: [{ name: kind-agent, context: { cluster: kind-agent, user: deploy-impact-agent, namespace: demo } }]
current-context: kind-agent
EOF
echo "dev/kubeconfig-agent written (token valid $duration)"
