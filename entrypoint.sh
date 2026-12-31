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
