#!/usr/bin/env bash
# PreToolUse(Bash) guard: kubectl / helm / argocd may only talk to a kind-* context.
# Exit 2 = block the tool call; stderr is shown to Claude.
set -u
input=$(cat)
cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // ""')
proj="${CLAUDE_PROJECT_DIR:-$(pwd)}"

# Only commands that invoke one of the cluster CLIs are checked.
if ! printf '%s' "$cmd" | grep -Eq '(^|[^[:alnum:]_./-])(kubectl|helm|argocd)([[:space:]]|$)'; then
  exit 0
fi

block() { echo "guard-kubectl: BLOCKED: $1" >&2; echo "Use KUBECONFIG=./dev/kubeconfig-kind (context kind-*)." >&2; exit 2; }

# Never touch the user's personal kubeconfig.
if printf '%s' "$cmd" | grep -Eq '(~|\$HOME|/Users/[^/]+)/\.kube'; then
  block "command references ~/.kube"
fi

# An explicit --context / --kube-context must be a kind-* context.
for ctx in $(printf '%s' "$cmd" | grep -Eo -- '--(kube-)?context[= ][^[:space:]]+' | sed -E 's/--(kube-)?context[= ]//'); do
  case "$ctx" in kind-*) ;; *) block "context '$ctx' is not a kind-* context" ;; esac
done
if printf '%s' "$cmd" | grep -Eq 'config[[:space:]]+(use-context|set-context|delete-context)[[:space:]]+[^k]'; then
  block "switching to a non-kind context"
fi

# Resolve the kubeconfig the command will use.
kc=$(printf '%s' "$cmd" | grep -Eo 'KUBECONFIG=[^[:space:];&|]+' | tail -1 | cut -d= -f2-)
[ -z "$kc" ] && kc=$(printf '%s' "$cmd" | grep -Eo -- '--kubeconfig[= ][^[:space:];&|]+' | tail -1 | sed -E 's/--kubeconfig[= ]//')
[ -z "$kc" ] && kc="${KUBECONFIG:-$HOME/.kube/config}"
kc=${kc//\"/}; kc=${kc//\'/}
kc=${kc//\$\{PWD\}/$proj}; kc=${kc//\$PWD/$proj}; kc=${kc//\$(pwd)/$proj}
kc=${kc//\$\{CLAUDE_PROJECT_DIR\}/$proj}; kc=${kc//\$CLAUDE_PROJECT_DIR/$proj}
case "$kc" in /*) ;; *) kc="$proj/${kc#./}" ;; esac

case "$kc" in
  "$proj"/dev/kubeconfig-*) ;;
  *) block "kubeconfig '$kc' is not a project dev/kubeconfig-* file" ;;
esac

# If the file exists, its current context must be kind-*. (It may not exist yet: `kind create cluster` writes it.)
if [ -f "$kc" ]; then
  cur=$(awk '/^current-context:/ {print $2}' "$kc")
  case "$cur" in kind-*|"") ;; *) block "current-context '$cur' in $kc is not kind-*" ;; esac
fi
exit 0
