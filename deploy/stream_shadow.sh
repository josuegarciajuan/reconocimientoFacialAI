#!/usr/bin/env bash
# =============================================================================
# stream_shadow.sh — ejecuta el runner del pipeline de stream en ESTE host.
#
# Uso:
#   bash deploy/stream_shadow.sh [--camaras 17,24] [--minutes 120]
#                                [--mode shadow|authority] [--resize 0.5]
#                                [--status]
#
# - Por defecto `--mode shadow`: mide sin escribir BD, galería, revisión ni clips.
# - `--mode authority` exige que no haya procesos legacy del motor (lo comprueba
#   el propio runner antes de arrancar).
# - `--status` imprime el último estado y sale.
#
# La URL RTSP lleva credenciales: el runner no las escribe en logs ni en estado.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"
PY="${PROYECTO}/motor/venv/bin/python"
STATUS_FILE="${PROYECTO}/motor/logs/stream_status.json"

MODE="shadow"
CAMS=""
MINUTES=""
RESIZE="0.5"
EXTRA=()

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
    --status) MODE="__status__" ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) EXTRA+=("$1") ;;
  esac
  shift
done

[ -x "$PY" ] || { echo "ERROR: no existe $PY" >&2; exit 2; }

export PYTHONPATH="${PROYECTO}${PYTHONPATH:+:${PYTHONPATH}}"

if [ "$MODE" = "__status__" ]; then
  exec "$PY" -m motor.stream_runner --status --status-file "$STATUS_FILE"
fi

case "$MODE" in
  shadow|authority) : ;;
  *) echo "ERROR: modo inválido: $MODE" >&2; exit 2 ;;
esac

ARGS=(--mode "$MODE" --resize "$RESIZE" --status-file "$STATUS_FILE")
[ -n "$CAMS" ] && ARGS+=(--camaras "$CAMS")
[ -n "$MINUTES" ] && ARGS+=(--minutes "$MINUTES")
ARGS+=("${EXTRA[@]}")

CPU_ARGS=()
if command -v taskset >/dev/null 2>&1 && [ "$(nproc)" -ge 8 ]; then
  CPU_ARGS=(taskset -c 2-7)
fi

echo "[stream] host=$(hostname) modo=${MODE} camaras=${CAMS:-todas} minutos=${MINUTES:-sin-límite}"
cd "$PROYECTO"
exec nice -n 10 "${CPU_ARGS[@]}" "$PY" -m motor.stream_runner "${ARGS[@]}"
