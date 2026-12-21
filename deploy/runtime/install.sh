#!/usr/bin/env bash
# Instalador reproducible del runtime JosVision (servicio rf-josvision-runtime).
#
# Uso (root):
#   bash deploy/runtime/install.sh [--enable] [--dry-run] [--python <bin>] [--model <ruta .task>]
#
#   --enable   instala dependencias aisladas, la unidad y arranca el servicio
#              (sin --enable solo comprueba estado, hash del modelo y entorno)
#   --dry-run  muestra lo que haria sin tocar systemd ni site-packages
#   --python   interprete con mediapipe (por defecto el venv propio de JosVision si existe)
#   --model    pose_landmarker_lite.task autorizado (sha256 fijado)
#
# Instalacion FUERA del checkout (requisito 15.9): los paquetes josvision_runtime,
# josvision y josvision_lab se copian al site-packages del interprete elegido; el
# servicio no depende de PYTHONPATH.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENABLE=0; DRY_RUN=0; PYTHON_BIN=""; MODEL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --enable) ENABLE=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --python) PYTHON_BIN="${2:-}"; shift ;;
        --model) MODEL="${2:-}"; shift ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "opcion desconocida: $1" >&2; exit 2 ;;
    esac
    shift
done

SRC="$DIR/deploy/systemd/rf-josvision-runtime.service"
DST="/etc/systemd/system/rf-josvision-runtime.service"
STATE_DIR="/var/lib/josvision-runtime"
MODEL_SHA="59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a"
MODEL="${MODEL:-$DIR/labs/josvision/src/josvision_lab/labui-assets/pose_landmarker_lite.task}"
if [ -z "$PYTHON_BIN" ] && [ -x /root/.venvs/josvision-runtime/bin/python ]; then
    PYTHON_BIN="/root/.venvs/josvision-runtime/bin/python"
fi
PYTHON_BIN="${PYTHON_BIN:-python3}"
EXTRALIBS="$(cd "$(dirname "$PYTHON_BIN")/.." 2>/dev/null && pwd)/extralibs/usr/lib/x86_64-linux-gnu"
[ -d "$EXTRALIBS" ] || EXTRALIBS=""

echo "[runtime] repo=$DIR"
echo "[runtime] python=$PYTHON_BIN  model=$MODEL"

if [ ! -f "$DIR/packages/josvision-runtime/pyproject.toml" ]; then
    echo "[runtime] ERROR: falta packages/josvision-runtime" >&2; exit 1
fi
if printf '%s' "$MODEL" | grep -q "motor/venv"; then
    echo "[runtime] ERROR: prohibido usar motor/venv para el runtime" >&2; exit 1
fi
if [ ! -f "$MODEL" ]; then
    echo "[runtime] ERROR: modelo inexistente: $MODEL" >&2; exit 1
fi
GOT_SHA="$(sha256sum "$MODEL" | awk '{print $1}')"
if [ "$GOT_SHA" != "$MODEL_SHA" ]; then
    echo "[runtime] ERROR: hash del modelo no coincide ($GOT_SHA != $MODEL_SHA)" >&2; exit 1
fi
echo "[runtime] modelo verificado sha256=$GOT_SHA"

install_packages() {
    local py="$1"
    local site
    site="$("$py" -c 'import site; print(site.getsitepackages()[0])')"
    echo "[runtime] instalando paquetes en $site (fuera del checkout)"
    rm -rf "$site/josvision_runtime" "$site/josvision" "$site/josvision_lab"
    cp -r "$DIR/packages/josvision-runtime/src/josvision_runtime" "$site/josvision_runtime"
    cp -r "$DIR/packages/josvision/src/josvision" "$site/josvision"
    cp -r "$DIR/labs/josvision/src/josvision_lab" "$site/josvision_lab"
    find "$site/josvision_runtime" "$site/josvision" "$site/josvision_lab" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
}

check_provider() {
    local py="$1"
    LD_LIBRARY_PATH="${EXTRALIBS}:${LD_LIBRARY_PATH:-}" "$py" - "$MODEL" <<'PY' || return 1
import json, sys
from josvision_runtime.inference import MediaPipePoseProvider
p = MediaPipePoseProvider(model_path=sys.argv[1])
i = p.info()
print(json.dumps({k: i.as_dict()[k] for k in ("name", "available", "unavailable_reason", "model_hash", "version")}))
p.close()
sys.exit(0 if i.available else 1)
PY
}

if [ "$DRY_RUN" = 1 ]; then
    echo "[runtime] --dry-run: instalaria paquetes en site-packages y la unidad $DST"
    exit 0
fi

if [ "$ENABLE" != 1 ]; then
    echo "[runtime] comprobacion de proveedor real (import desde site-packages si ya existe):"
    check_provider "$PYTHON_BIN" || echo "[runtime] proveedor real NO disponible todavia (usa --enable para instalar)"
    echo "[runtime] modo comprobacion: no se instala ni arranca (usa --enable para activarlo)"
    exit 0
fi

[ "$(id -u)" -eq 0 ] || { echo "ERROR: ejecuta como root" >&2; exit 2; }

install_packages "$PYTHON_BIN"
echo "[runtime] comprobando proveedor real instalado (sin PYTHONPATH):"
if ! check_provider "$PYTHON_BIN"; then
    echo "[runtime] ERROR: el proveedor real no carga tras instalar; no se declara el servicio listo" >&2
    exit 1
fi

mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
REVISION="$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)"
python3 - "$SRC" "$DST" "$DIR" "$PYTHON_BIN" "$MODEL" "$EXTRALIBS" <<'PY'
import sys
src, dst, repo, py, model, extra = sys.argv[1:7]
s = open(src, encoding="utf-8").read()
for k, v in (("@REPO@", repo), ("@PYTHON@", py), ("@MODEL@", model), ("@EXTRALIBS@", extra)):
    s = s.replace(k, v)
open(dst, "w", encoding="utf-8").write(s)
PY
systemctl daemon-reload
systemctl enable rf-josvision-runtime.service >/dev/null 2>&1 || true
systemctl restart rf-josvision-runtime.service

for i in $(seq 1 20); do
    if curl -fsS --max-time 1 http://127.0.0.1:8795/healthz >/dev/null 2>&1; then break; fi
    sleep 0.5
done
if ! systemctl is-active --quiet rf-josvision-runtime.service; then
    echo "[runtime] ERROR: rf-josvision-runtime no arranco; ver journalctl -u rf-josvision-runtime -n 40" >&2
    exit 1
fi
if ! curl -fsS --max-time 2 http://127.0.0.1:8795/readyz >/dev/null 2>&1; then
    echo "[runtime] ERROR: /readyz no esta listo (modelo/proveedor); ver /readyz" >&2
    curl -sS --max-time 2 http://127.0.0.1:8795/readyz || true
    exit 1
fi
echo "[runtime] rf-josvision-runtime ACTIVE y READY en 127.0.0.1:8795 (revision ${REVISION:0:12})"
echo "[runtime] estado: $(curl -sS --max-time 2 http://127.0.0.1:8795/readyz)"
echo "[runtime] reversión: systemctl disable --now rf-josvision-runtime.service && rm -f $DST"
