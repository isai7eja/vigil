#!/usr/bin/env bash
# Stop hook: run `pytest -q` if Python files changed since the last green run.
# Respects stop_hook_active so it never loops. Exit 2 + stderr = Claude must keep working.
input=$(cat)
[ "$(printf '%s' "$input" | jq -r '.stop_hook_active // false')" = "true" ] && exit 0
cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0
mkdir -p dev/.state
stamp=dev/.state/pytest-hash
cur=$(find src tests -name '*.py' -print0 2>/dev/null | sort -z | xargs -0 shasum 2>/dev/null | shasum | cut -c1-40)
[ -f "$stamp" ] && [ "$(cat "$stamp")" = "$cur" ] && exit 0
if out=$(uv run --quiet pytest -q 2>&1); then
  echo "$cur" > "$stamp"; exit 0
fi
echo "pytest failed:" >&2; printf '%s\n' "$out" | tail -40 >&2
exit 2
