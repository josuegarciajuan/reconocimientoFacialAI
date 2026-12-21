#!/usr/bin/env bash
# Instala/actualiza la UI de laboratorio JosVision (/rf/lab) como unit systemd
# en este host (liveyourdre2). Escucha SOLO en 127.0.0.1:8790 y no toca el
# panel, Apache ni el motor facial. Lo llama deploy/ojos/deploy_ojos.sh cuando
# cambia labs/josvision, packages/josvision o deploy/labui.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC="$DIR/deploy/labui/rf-labui.service"
DST="/etc/systemd/system/rf-labui.service"
STATE_DIR="/var/lib/josvision-labui"

if [ ! -f "$SRC" ]; then
    echo "[labui] ERROR: falta $SRC" >&2
    exit 1
fi

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"

sed "s|/root/reconocimientoFacial|$DIR|g" "$SRC" > "$DST"
systemctl daemon-reload

# Un labui lanzado a mano (sin systemd) ocuparía el 8790: se retira antes de
# arrancar la unit. Solo coincide con el módulo del laboratorio.
pkill -f 'python3 -m josvision_lab labui' 2>/dev/null || true
sleep 1

systemctl enable rf-labui.service >/dev/null 2>&1 || true
systemctl restart rf-labui.service
sleep 1
if systemctl is-active --quiet rf-labui.service; then
    echo "[labui] rf-labui activo (http://127.0.0.1:8790/rf/lab, estado en $STATE_DIR)"
else
    echo "[labui] ERROR: rf-labui no arrancó; ver: journalctl -u rf-labui -n 40" >&2
    exit 1
fi
