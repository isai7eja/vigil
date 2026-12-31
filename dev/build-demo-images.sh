#!/usr/bin/env bash
# Builds the demo service's source repo (dev/demo-src, its own git repo) and images, tags follow the image-tag convention:
#   v1.0.0-<sha>  normal
#   v1.0.1-<sha>  same code, new tag (no-op deploy)
#   v2.0.0-<sha>  memory leak on by default (~1 MiB / 3s, anon memory, counts in working set)
#   v2.1.0-<sha>  CPU regression (busy loop ~30% of one core)
#   v3.0.0-<sha>  normal again
# Images are loaded into kind. Re-running is idempotent (existing commits are reused).
set -euo pipefail
cd "$(dirname "$0")"
export PATH="$PWD/bin:$PATH"
BASE=ghcr.io/stefanprodan/podinfo:6.9.2
SRC=demo-src
IMG=demo/podinfo

mkdir -p "$SRC"
if [ ! -d "$SRC/.git" ]; then
  git -C "$SRC" init -q -b main
  git -C "$SRC" config user.email demo@example.invalid
  git -C "$SRC" config user.name "Demo Dev"
fi

commit() { # $1=version $2=message $3=leak $4=cpu
  local ver=$1 msg=$2 leak=$3 cpu=$4
  local existing
  existing=$(git -C "$SRC" log --format=%h --grep="^release $ver:" -n1 || true)
  if [ -z "$existing" ]; then
    cat > "$SRC/Dockerfile" <<EOF
FROM $BASE
COPY --chown=app:app entrypoint.sh /home/app/entrypoint.sh
ENV LEAK=$leak CPU_BURN=$cpu APP_VERSION=$ver
ENTRYPOINT ["/bin/sh", "/home/app/entrypoint.sh"]
EOF
    cat > "$SRC/entrypoint.sh" <<'EOF'
#!/bin/sh
# Demo behaviours toggled by env (defaults baked per release).
if [ "$LEAK" = "on" ]; then
  awk 'BEGIN { s=""; while (1) { s = s sprintf("%1048576s", "x"); system("sleep 3") } }' &
fi
if [ "$CPU_BURN" = "on" ]; then
  # ~30% of one core: spin 0.3s, sleep 0.7s
  awk 'BEGIN { while (1) { n = 0; while (n < 2250000) n++; system("sleep 0.7") } }' &
fi
# Runtime feature flags (no deploy): files in /flags (ConfigMap podinfo-flags, managed by dev/flags.sh).
if [ -d /flags ] || [ "$FLAGS" = "on" ]; then
  (
    leak_pid=""; cpu_pid=""
    while true; do
      leak=$(cat /flags/leak 2>/dev/null || echo off); cpu=$(cat /flags/cpu 2>/dev/null || echo off)
      if [ "$leak" = on ] && [ -z "$leak_pid" ]; then
        awk 'BEGIN { s=""; while (1) { s = s sprintf("%1048576s", "x"); system("sleep 3") } }' & leak_pid=$!
      elif [ "$leak" != on ] && [ -n "$leak_pid" ]; then kill "$leak_pid"; leak_pid=""; fi
      if [ "$cpu" = on ] && [ -z "$cpu_pid" ]; then
        awk 'BEGIN { while (1) { n = 0; while (n < 2250000) n++; system("sleep 0.7") } }' & cpu_pid=$!
      elif [ "$cpu" != on ] && [ -n "$cpu_pid" ]; then kill "$cpu_pid"; cpu_pid=""; fi
      sleep 10
    done
  ) &
fi
exec /home/app/podinfo --port=9898 --port-metrics=9797 --level=info "$@"
EOF
    git -C "$SRC" add -A
    git -C "$SRC" commit -q --allow-empty -m "release $ver: $msg"
    existing=$(git -C "$SRC" log --format=%h -n1)
  fi
  local tag="v$ver-$existing"
  if ! docker image inspect "$IMG:$tag" >/dev/null 2>&1; then
    local wt; wt=$(mktemp -d)
    git -C "$SRC" archive "$existing" | tar -x -C "$wt"
    docker build -q -t "$IMG:$tag" \
      --label org.opencontainers.image.revision="$(git -C "$SRC" rev-parse "$existing")" "$wt" >/dev/null
    rm -rf "$wt"
  fi
  kind load docker-image "$IMG:$tag" --name deploy-impact >/dev/null
  echo "$ver $tag"
}

commit 1.0.0 "DEMO-1 initial podinfo service" off off
commit 1.0.1 "DEMO-2 bump build, no code change" off off
commit 2.0.0 "DEMO-3 add response cache (introduces leak)" on off
commit 2.1.0 "DEMO-4 add payload checksum (cpu heavy)" off on
commit 3.0.0 "DEMO-5 fix cache eviction" off off
# From here on the entrypoint also reads runtime flags (/flags) — used for "leak without a deploy".
commit 3.1.0 "DEMO-6 runtime feature flags" off off
# Deploy train for batch reviews: four versions shipped minutes apart, leak introduced in the 3rd.
commit 4.0.0 "DEMO-7 add search endpoint" off off
commit 4.1.0 "DEMO-8 tune logging" off off
commit 4.2.0 "DEMO-9 cache search results (leak)" on off
commit 4.3.0 "DEMO-10 update dependencies" on off
