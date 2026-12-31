#!/usr/bin/env bash
# Run a command with the Slack test workspace credentials from local-secrets.yaml as environment variables.
#   dev/with-local-secrets.sh uv run deploy-impact --config config/tasks.local.yaml investigate --once
# local-secrets.yaml is git- and docker-ignored; nothing here prints the values.
set -euo pipefail
cd "$(dirname "$0")/.."
eval "$(uv run python -c '
import shlex, yaml
for k, v in (yaml.safe_load(open("local-secrets.yaml"))["stringData"] or {}).items():
    if v: print(f"export {k}={shlex.quote(str(v))}")
')"
exec "$@"
