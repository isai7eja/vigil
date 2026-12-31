#!/usr/bin/env bash
# Roll the demo app to a version via GitOps: dev/deploy-version.sh 2.0.0   (matches tag v2.0.0-<sha>)
set -euo pipefail
cd "$(dirname "$0")/.."
ver=$1
tag=$(docker images demo/podinfo --format '{{.Tag}}' | grep "^v$ver-" | head -1)
[ -n "$tag" ] || { echo "no image for version $ver (run dev/build-demo-images.sh)"; exit 1; }
sed -i.bak -E "s#image: demo/podinfo:[^ ]+#image: demo/podinfo:$tag#" dev/gitops/apps/demo/podinfo.yaml && rm -f dev/gitops/apps/demo/podinfo.yaml.bak
git -C dev/gitops commit -qam "deploy podinfo $tag" && echo "committed $tag"
dev/gitops-push.sh
