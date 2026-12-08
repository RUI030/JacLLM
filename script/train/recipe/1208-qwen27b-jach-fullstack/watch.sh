#!/usr/bin/env bash
# Watchdog for run.sh (2026-12-08 user rules): every 30 s log RAM, swap, VRAM and disk; stop the run (SIGINT to the
# training/merge process tree, then SIGTERM) when host RAM use goes over 90% or the disk over 80%.
# PAUSE_AT (e.g. "09:00"): at that time, if training has not produced a final adapter, stop it the same way; the
# checkpoints already saved stay (resume with train.py --resume). Usage: watch.sh <run.sh pid> [log]
set -u
RUN=$1; LOG=${2:-/dev/stdout}; PAUSE_AT=${PAUSE_AT:-}
OUT=$(cd "$(dirname "$0")/../../../.." && pwd)/output/adapter/1208-qwen27b-jach-fullstack/sft
tree() { local p=$1; echo $p; for c in $(pgrep -P $p); do tree $c; done; }
stop() { echo "$(date '+%F %T') STOP: $*" >> "$LOG"; for p in $(tree $RUN | tac); do kill -INT $p 2>/dev/null; done
         sleep 60; for p in $(tree $RUN | tac); do kill -TERM $p 2>/dev/null; done; exit 0; }
while kill -0 $RUN 2>/dev/null; do
  read -r tot used <<<"$(free -m | awk '/^Mem:/{print $2, $2-$7}')"
  ram=$(( 100 * used / tot )); disk=$(df --output=pcent / | tail -1 | tr -dc 0-9)
  vram=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -1)
  swap=$(free -m | awk '/^Swap:/{print $3}')
  echo "$(date '+%F %T') ram=${ram}% (${used}MB) swap=${swap}MB vram=${vram}MB disk=${disk}%" >> "$LOG"
  [ "$ram" -gt 90 ] && stop "RAM ${ram}% > 90%"
  [ "$disk" -gt 80 ] && stop "disk ${disk}% > 80%"
  if [ -n "$PAUSE_AT" ] && [ "$(date +%H:%M)" = "$PAUSE_AT" ] && [ ! -f "$OUT/adapter/adapter_model.safetensors" ]; then
    stop "PAUSE_AT $PAUSE_AT reached without a final adapter (checkpoints kept)"
  fi
  sleep 30
done
