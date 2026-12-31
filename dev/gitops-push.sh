#!/usr/bin/env bash
# Push dev/gitops (local clone of the GitOps branch) to GitHub: isai7eja/vigil, branch `gitops`.
# Argo CD watches that branch (public repo → no credentials in the cluster). Uses the gh CLI login.
set -euo pipefail
cd "$(dirname "$0")/.."
git -C dev/gitops -c credential.helper= -c 'credential.helper=!gh auth git-credential' \
  push -q https://github.com/isai7eja/vigil.git main:gitops
git -C dev/gitops rev-parse HEAD
