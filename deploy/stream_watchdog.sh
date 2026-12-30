#!/usr/bin/env bash
# stream_watchdog.sh — vigilante externo del motor (V4.12).
# Lo lanza rf-watchdog.timer cada minuto. Comprueba la salud REAL de captura
# (estado fresco, latido de inferencia, cámaras con fotogramas) y reinicia la
# unidad afectada solo si está habilitada (nunca reactiva el standby).
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYBIN="$DIR/motor/venv/bin/python"
[ -x "$PYBIN" ] || PYBIN="python3"
cd "$DIR" || exit 0
run_one() {
    "$PYBIN" -m motor.audit.watchdog_stream \
        --status "motor/logs/$1" --unit "$2" --reiniciar \
        --log motor/logs/watchdog.jsonl --silencio-ok || true
}
run_one stream_status.json rf-stream
run_one stream_status_viavalentia.json rf-stream-viavalentia
exit 0
