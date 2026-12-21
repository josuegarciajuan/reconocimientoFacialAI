#!/usr/bin/env bash
# Instala/actualiza la UI de laboratorio JosVision (/rf/lab) como unit systemd
# en este host (liveyourdre2). Escucha SOLO en 127.0.0.1:8790 y no toca el
# panel, Apache ni el motor facial. Lo llama deploy/ojos/deploy_ojos.sh cuando
# cambia labs/josvision, packages/josvision*, deploy/labui o la unit no existe.
#
# Usa el venv propio de JosVision (con MediaPipe) si existe, instala los
# paquetes FUERA del checkout (site-packages) y activa el runtime de
# percepcion (JOSVISION_LABUI_REALTIME=1) para que LAT-01 consuma JVR1.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC="$DIR/deploy/labui/rf-labui.service"
DST="/etc/systemd/system/rf-labui.service"
STATE_DIR="/var/lib/josvision-labui"
MODEL="${JOSVISION_MEDIAPIPE_MODEL:-$DIR/labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task}"

PYTHON_BIN="${JOSVISION_LABUI_PYTHON:-}"
if [ -z "$PYTHON_BIN" ] && [ -x /root/.venvs/josvision-runtime/bin/python ]; then
    PYTHON_BIN="/root/.venvs/josvision-runtime/bin/python"
fi
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
EXTRALIBS="$(cd "$(dirname "$PYTHON_BIN")/.." 2>/dev/null && pwd)/extralibs/usr/lib/x86_64-linux-gnu"
[ -d "$EXTRALIBS" ] || EXTRALIBS=""

if [ ! -f "$SRC" ]; then
    echo "[labui] ERROR: falta $SRC" >&2
    exit 1
fi

# Paquetes instalados fuera del checkout (no depender de PYTHONPATH).
SITE="$("$PYTHON_BIN" -c 'import site; print(site.getsitepackages()[0])')"
if [ -w "$SITE" ]; then
    rm -rf "$SITE/josvision_runtime" "$SITE/josvision" "$SITE/josvision_lab"
    cp -r "$DIR/packages/josvision-runtime/src/josvision_runtime" "$SITE/josvision_runtime"
    cp -r "$DIR/packages/josvision/src/josvision" "$SITE/josvision"
    cp -r "$DIR/labs/josvision/src/josvision_lab" "$SITE/josvision_lab"
    find "$SITE/josvision_runtime" "$SITE/josvision" "$SITE/josvision_lab" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
    echo "[labui] paquetes instalados en $SITE"
fi

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"

python3 - "$SRC" "$DST" "$DIR" "$PYTHON_BIN" "$MODEL" "$EXTRALIBS" <<'PY'
import sys
src, dst, repo, py, model, extra = sys.argv[1:7]
s = open(src, encoding="utf-8").read()
for k, v in (("@REPO@", repo), ("@PYTHON@", py), ("@MODEL@", model), ("@EXTRALIBS@", extra)):
    s = s.replace(k, v)
open(dst, "w", encoding="utf-8").write(s)
PY
systemctl daemon-reload

# Un labui lanzado a mano (sin systemd) ocuparia el 8790: se retira antes de
# arrancar la unit. Solo coincide con el modulo del laboratorio.
pkill -f 'python3 -m josvision_lab labui' 2>/dev/null || true
sleep 1

systemctl enable rf-labui.service >/dev/null 2>&1 || true
systemctl restart rf-labui.service
for i in $(seq 1 20); do
    if curl -fsS --max-time 1 http://127.0.0.1:8790/rf/lab/api/status >/dev/null 2>&1; then break; fi
    sleep 0.5
done
if systemctl is-active --quiet rf-labui.service; then
    echo "[labui] rf-labui activo (http://127.0.0.1:8790/rf/lab, estado en $STATE_DIR)"
else
    echo "[labui] ERROR: rf-labui no arrancó; ver: journalctl -u rf-labui -n 40" >&2
    exit 1
fi
