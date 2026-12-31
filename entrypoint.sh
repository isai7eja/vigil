#!/bin/sh
# Demo behaviours toggled by env (defaults baked per release).
if [ "$LEAK" = "on" ]; then
  awk 'BEGIN { s=""; while (1) { s = s sprintf("%1048576s", "x"); system("sleep 3") } }' &
fi
if [ "$CPU_BURN" = "on" ]; then
  # ~30% of one core: spin 0.3s, sleep 0.7s
  awk 'BEGIN { while (1) { n = 0; while (n < 2250000) n++; system("sleep 0.7") } }' &
fi
exec /home/app/podinfo --port=9898 --port-metrics=9797 --level=info "$@"
