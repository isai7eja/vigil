#!/usr/bin/env bash
# Build deploy-impact, load it into kind, render its manifests into the GitOps repo and push.
# Argo CD (Application `deploy-impact`) then deploys it — exactly as in production.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH=$PWD/dev/bin:$PATH KUBECONFIG=$PWD/dev/kubeconfig-kind
sha=$(git rev-parse --short HEAD); [ -z "$(git status --porcelain -- src config Dockerfile pyproject.toml uv.lock)" ] || sha="$sha-dirty$(date +%s)"
tag="0.1.0-$sha"
docker build -q -t "deploy-impact:$tag" . >/dev/null
kind load docker-image "deploy-impact:$tag" --name deploy-impact >/dev/null 2>&1
out=dev/gitops/deploy-impact; mkdir -p "$out"
cp dev/gitops-template/deploy-impact/rbac.yaml dev/gitops-template/deploy-impact/agent-rbac.yaml \
  deploy/rules/deploy-impact-rules.yaml "$out/"
for f in app.yaml node-inspector.yaml investigator.yaml; do
  sed "s/IMAGE_TAG/$tag/g" "dev/gitops-template/deploy-impact/$f" > "$out/$f"
done
kubectl create configmap deploy-impact-config -n deploy-impact --dry-run=client -o yaml \
  --from-file=tasks.yaml=config/tasks.yaml --from-file=tasks.kind.yaml=config/tasks.kind.yaml \
  --from-file=narrator_prompt.md=config/narrator_prompt.md > "$out/config.yaml"
git -C dev/gitops add -A
git -C dev/gitops commit -qm "deploy-impact $tag" && echo "committed deploy-impact $tag" || echo "no change"
dev/gitops-push.sh >/dev/null
echo "$tag"
