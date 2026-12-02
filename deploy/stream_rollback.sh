#!/usr/bin/env bash
# =============================================================================
# stream_rollback.sh — vuelve del pipeline de stream al motor legacy.
#
#   1. detiene el runner de stream (drain/kill acotado),
#   2. verifica que no queda ningún escritor del stream,
#   3. arranca capturador/detector/clasificador legacy,
#   4. verifica que quedan activos y que rf-live sigue arriba.
#
# No toca datos. El spool se conserva para diagnóstico.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "[rollback] deteniendo runner de stream"
bash "${SCRIPT_DIR}/stream_stop.sh" || true

RUNNERS="$(pgrep -cf 'motor[.]stream_runner' 2>/dev/null || true)"
if [ "${RUNNERS:-0}" -ne 0 ]; then
  echo "ERROR: quedan ${RUNNERS} procesos stream; no se arranca legacy" >&2
  exit 1
fi

echo "[rollback] arrancando legacy"
for svc in rf-capturador rf-detector rf-clasificador; do
  systemctl start "$svc" 2>/dev/null || true
done
sleep 5

FAIL=0
for svc in rf-capturador rf-detector rf-clasificador rf-live; do
  st="$(systemctl is-active "$svc" 2>/dev/null || true)"
  printf '  %-22s %s\n' "$svc" "$st"
  [ "$st" = "active" ] || FAIL=1
done

if [ "$FAIL" -ne 0 ]; then
  echo "[rollback] ERROR: algún servicio no quedó activo" >&2
  exit 1
fi
echo "[rollback] OK: legacy activo y rf-live arriba"
