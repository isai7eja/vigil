#!/usr/bin/env bash
# promtool check rules on deploy/rules/*.yaml (PrometheusRule → plain rule file). Used locally and in CI.
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp=$PWD/dev/.state/rules-check; mkdir -p "$tmp"  # under $HOME: colima only shares home paths into the VM
for f in deploy/rules/*.yaml; do
  uv run python -c "import sys,yaml; d=yaml.safe_load(open(sys.argv[1])); yaml.safe_dump(d['spec'], open(sys.argv[2],'w'))" "$f" "$tmp/$(basename "$f")"
done
docker run --rm -v "$tmp:/rules:ro" --entrypoint sh prom/prometheus:v3.5.0 -c 'promtool check rules /rules/*.yaml'
