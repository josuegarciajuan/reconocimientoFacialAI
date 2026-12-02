#!/usr/bin/env bash
# stream_stop.sh — detiene el runner de stream de ESTE proyecto.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"
PIDFILE="${PROYECTO}/motor/logs/stream_runner.pid"

stop_pid() {
  local pid="$1"
  [ -n "$pid" ] || return 0
  kill -0 "$pid" 2>/dev/null || return 0
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.5
  done
  kill -KILL "$pid" 2>/dev/null || true
}

if [ -f "$PIDFILE" ]; then
  stop_pid "$(cat "$PIDFILE" 2>/dev/null || true)"
  rm -f "$PIDFILE"
fi

# Huérfanos (p. ej. tras un reinicio): patrón con bracket para no matarse a sí mismo.
PIDS="$(pgrep -f 'motor[.]stream_runner' 2>/dev/null || true)"
if [ -n "$PIDS" ]; then
  for p in $PIDS; do stop_pid "$p"; done
fi

sleep 1
RESTANTES="$(pgrep -cf 'motor[.]stream_runner' 2>/dev/null || true)"
echo "[stream] runner detenido (restantes=${RESTANTES:-0})"
[ "${RESTANTES:-0}" -eq 0 ]
