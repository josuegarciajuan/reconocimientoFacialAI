#!/bin/bash
# =============================================================================
# scene_capture.sh — captura corta a demanda de UNA cámara (banco de escenas)
#
# Copia de flujo (sin recodificar) de N segundos de una cámara a
# motor/sandbox_stream/guiado/<etiqueta>.mp4. No toca la cola, motor/videos ni la BD.
#
# Uso:
#   bash motor/scripts/stream_bench/scene_capture.sh <cam> <segundos> <etiqueta> [segundos_espera]
#
#   <etiqueta>: E2_acercarse_cam17, E6_cruce_cam14, ...
#   [segundos_espera]: retardo antes de empezar (para dar tiempo a colocarse). Default 0.
#
# Requiere php + config/rutas.php + libs/db.php (este checkout).
# =============================================================================
set -euo pipefail

CAM="${1:?uso: scene_capture.sh <cam> <segundos> <etiqueta> [espera]}"
SEGS="${2:?faltan segundos}"
LABEL="${3:?falta etiqueta}"
ESPERA="${4:-0}"

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
OUT="$DIR/motor/sandbox_stream/guiado"
mkdir -p "$OUT"

URL="$(cd "$DIR" && php -r '
require_once("config/rutas.php"); require_once("libs/db.php");
$r = DB::selectOne("SELECT url_conexion FROM camaras WHERE id = ? AND sistema = 0", [(int)$argv[1]]);
echo $r ? $r["url_conexion"] : "";
' "$CAM")"
if [ -z "$URL" ]; then
    echo "ERROR: cámara $CAM sin url_conexion" >&2
    exit 2
fi

if [ "$ESPERA" != "0" ]; then
    echo "esperando ${ESPERA}s antes de capturar…"
    sleep "$ESPERA"
fi

DEST="$OUT/${LABEL}.mp4"
echo "grabando cam $CAM -> $DEST (${SEGS}s)"
ffmpeg -hide_banner -loglevel error -y -rtsp_transport tcp -fflags +genpts \
    -i "$URL" -t "$SEGS" -an -c:v copy -tag:v hvc1 -movflags +faststart \
    -f mp4 "$DEST"

if [ -s "$DEST" ]; then
    printf 'ok %s  %s  %ss\n' "$DEST" "$(du -h "$DEST" | cut -f1)" "$SEGS"
    ffprobe -v error -show_entries format=duration:stream=width,height,avg_frame_rate \
        -of default=noprint_wrappers=1 "$DEST" | tr '\n' ' '
    echo
else
    echo "ERROR: fichero vacío" >&2
    exit 3
fi
