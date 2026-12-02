#!/usr/bin/env bash
# =============================================================================
# stream_start.sh — arranca el runner de stream en segundo plano.
#
#   bash deploy/stream_start.sh [--mode shadow|authority] [--camaras 17,24]
#                               [--minutes 120] [--resize 0.5]
#
# - shadow (por defecto): no escribe BD, galería, revisión ni clips.
# - authority: exige que los daemons legacy estén parados (doble escritura).
# - Deja PID en motor/logs/stream_runner.pid y log en motor/logs/stream_runner.log.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"
PY="${PROYECTO}/motor/venv/bin/python"
LOGDIR="${PROYECTO}/motor/logs"
PIDFILE="${LOGDIR}/stream_runner.pid"
STATUS_FILE="${LOGDIR}/stream_status.json"

MODE="shadow"; CAMS=""; MINUTES=""; RESIZE="0.5"
while [ $# -gt 0 ]; do
  case "$1" in
    --mode) MODE="${2:-shadow}"; shift ;;
    --mode=*) MODE="${1#--mode=}" ;;
    --camaras) CAMS="${2:-}"; shift ;;
    --camaras=*) CAMS="${1#--camaras=}" ;;
    --minutes) MINUTES="${2:-}"; shift ;;
    --minutes=*) MINUTES="${1#--minutes=}" ;;
    --resize) RESIZE="${2:-0.5}"; shift ;;
    --resize=*) RESIZE="${1#--resize=}" ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "flag desconocida: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$MODE" in
  shadow|authority) : ;;
  *) echo "ERROR: modo inválido: $MODE" >&2; exit 2 ;;
esac

[ -x "$PY" ] || { echo "ERROR: no existe $PY" >&2; exit 2; }
mkdir -p "$LOGDIR"

if [ -f "$PIDFILE" ]; then
  OLDPID="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [ -n "$OLDPID" ] && kill -0 "$OLDPID" 2>/dev/null; then
    echo "ERROR: el runner ya está vivo (pid $OLDPID). Usa deploy/stream_stop.sh" >&2
    exit 1
  fi
  rm -f "$PIDFILE"
fi

if [ "$MODE" = "authority" ]; then
  # Solo los PRODUCTORES legacy (captura/extracción) deben estar parados.
  # `rf-clasificador` es la ingesta PHP (clasificadorV2.php) y es necesaria
  # para publicar las fotos en BD; no compite con el stream.
  for svc in rf-capturador rf-detector; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
      echo "ERROR: $svc activo; authority exige legacy parado (doble escritura)" >&2
      exit 1
    fi
  done
fi

export PYTHONPATH="${PROYECTO}${PYTHONPATH:+:${PYTHONPATH}}"

ARGS=(--mode "$MODE" --resize "$RESIZE" --status-file "$STATUS_FILE")
[ -n "$CAMS" ] && ARGS+=(--camaras "$CAMS")
[ -n "$MINUTES" ] && ARGS+=(--minutes "$MINUTES")

CPU_ARGS=()
if command -v taskset >/dev/null 2>&1 && [ "$(nproc)" -ge 8 ]; then
  CPU_ARGS=(taskset -c 2-7)
fi

cd "$PROYECTO"
setsid nohup nice -n 10 "${CPU_ARGS[@]}" "$PY" -m motor.stream_runner "${ARGS[@]}" \
  >> "${LOGDIR}/stream_runner.log" 2>&1 < /dev/null &
echo $! > "$PIDFILE"
sleep 5

PID="$(cat "$PIDFILE" 2>/dev/null || true)"
if [ -z "$PID" ] || ! kill -0 "$PID" 2>/dev/null; then
  echo "ERROR: el runner no arrancó; revisa ${LOGDIR}/stream_runner.log" >&2
  rm -f "$PIDFILE"
  exit 1
fi

echo "[stream] iniciado pid=$PID modo=$MODE camaras=${CAMS:-todas} minutos=${MINUTES:-sin-límite}"
echo "[stream] estado: bash deploy/stream_status.sh"
