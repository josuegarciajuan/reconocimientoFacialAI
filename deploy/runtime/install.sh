#!/usr/bin/env bash
# Instalador del runtime de percepcion de JosVision (OPCIONAL, activacion controlada).
#
# NO lo invoca deploy_all.sh / deploy_ojos.sh: instalar/activar el runtime es una
# decision explicita del operador. Por defecto solo valida e informa.
#
# Uso:
#   bash deploy/runtime/install.sh [--enable] [--dry-run] [--python <bin>] [--model <ruta .task>]
#
#   --enable   instala la unit y la arranca (si no se pasa, solo comprueba)
#   --dry-run  muestra lo que haria sin tocar systemd
#   --python   interprete con el extra pose-mediapipe (venv propio de JosVision)
#   --model    modelo pose_landmarker_lite.task autorizado (sha256 fijado)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENABLE=0; DRY_RUN=0; PYTHON_BIN=""; MODEL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --enable) ENABLE=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --python) PYTHON_BIN="${2:-}"; shift ;;
        --model) MODEL="${2:-}"; shift ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "opcion desconocida: $1" >&2; exit 2 ;;
    esac
    shift
done

SRC="$DIR/deploy/systemd/rf-josvision-runtime.service"
DST="/etc/systemd/system/rf-josvision-runtime.service"
STATE_DIR="/var/lib/josvision-runtime"
MODEL="${MODEL:-$DIR/labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task}"

if [ ! -f "$SRC" ]; then
    echo "[runtime] ERROR: falta $SRC" >&2
    exit 1
fi

echo "[runtime] comprobacion de aislamiento"
if [ ! -f "$DIR/packages/josvision-runtime/pyproject.toml" ]; then
    echo "[runtime] ERROR: falta packages/josvision-runtime" >&2
    exit 1
fi
if printf '%s' "$MODEL" | grep -q "motor/venv"; then
    echo "[runtime] ERROR: prohibido usar motor/venv para el runtime" >&2
    exit 1
fi

echo "[runtime] nucleo importable (solo biblioteca estandar):"
PYTHONPATH="$DIR/packages/josvision-runtime/src" python3 -c "import josvision_runtime; print('  josvision_runtime', josvision_runtime.__version__)"

if [ -n "$PYTHON_BIN" ]; then
    echo "[runtime] proveedor real con $PYTHON_BIN:"
    PYTHONPATH="$DIR/packages/josvision-runtime/src" "$PYTHON_BIN" - "$MODEL" <<'PY' || true
import json, sys
from josvision_runtime.inference import MediaPipePoseProvider
p = MediaPipePoseProvider(model_path=sys.argv[1])
info = p.info()
print(json.dumps({k: info.as_dict()[k] for k in ("name", "available", "unavailable_reason", "model_hash", "version")}))
p.close()
PY
fi

if [ "$ENABLE" != 1 ]; then
    echo "[runtime] modo comprobacion: no se instala ni arranca (usa --enable para activarlo)"
    exit 0
fi

if [ "$DRY_RUN" = 1 ]; then
    echo "[runtime] --dry-run: se instalaria $DST y se reiniciaria rf-josvision-runtime.service"
    exit 0
fi

mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
sed "s|/root/reconocimientoFacial|$DIR|g" "$SRC" > "$DST"
systemctl daemon-reload
systemctl enable rf-josvision-runtime.service >/dev/null 2>&1 || true
systemctl restart rf-josvision-runtime.service
sleep 1
if systemctl is-active --quiet rf-josvision-runtime.service; then
    echo "[runtime] rf-josvision-runtime activo (127.0.0.1:8795)"
else
    echo "[runtime] ERROR: rf-josvision-runtime no arranco; ver journalctl -u rf-josvision-runtime" >&2
    exit 1
fi

echo "[runtime] reversión: systemctl disable --now rf-josvision-runtime.service && rm -f $DST"
