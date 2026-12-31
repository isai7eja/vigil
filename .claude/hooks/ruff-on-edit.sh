#!/usr/bin/env bash
# PostToolUse(Edit|Write): format + autofix edited Python files. Never blocks.
input=$(cat)
f=$(printf '%s' "$input" | jq -r '.tool_input.file_path // ""')
case "$f" in *.py) ;; *) exit 0 ;; esac
[ -f "$f" ] || exit 0
cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0
uv run --quiet ruff format "$f" >/dev/null 2>&1
uv run --quiet ruff check --fix --quiet "$f" >&2 || true
exit 0
