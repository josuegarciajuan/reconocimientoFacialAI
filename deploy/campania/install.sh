#!/usr/bin/env bash
# =============================================================================
# install.sh — instala las units de la campaña de recall según la máquina.
#
#   liveyourdre2 (dev)  -> rf-campania-pull.timer + rf-campania-oracle.timer
#   mail         (prod) -> rf-campania-record.service
#
# Uso:  sudo bash deploy/campania/install.sh [--dry-run] [--all]
#   --all  instala todas las units (útil en una máquina que haga ambos papeles).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/../.." && pwd)"
SYS_DIR="${PROYECTO}/deploy/systemd"

DRY=0
ALL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --all) ALL=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Flag desconocida: $1" >&2; exit 2 ;;
  esac
  shift
done

HOST="$(hostname)"
run() {
  if [ "$DRY" = 1 ]; then echo "  (dry-run) $*"; else "$@"; fi
}

install_unit() {
  local u="$1"
  [ -f "${SYS_DIR}/${u}" ] || { echo "falta ${SYS_DIR}/${u}" >&2; return 1; }
  echo "==> ${u}"
  if [ "$DRY" = 1 ]; then
    echo "  (dry-run) instalar ${u} (sed ${PROYECTO}) en /etc/systemd/system/"
    return 0
  fi
  sed "s|/root/reconocimientoFacial|${PROYECTO}|g" "${SYS_DIR}/${u}" \
    > "/etc/systemd/system/${u}"
  chmod 0644 "/etc/systemd/system/${u}"
}

echo "==> host=${HOST} proyecto=${PROYECTO}"

case "${HOST}" in
  mail)
    install_unit rf-campania-record.service
    run systemctl daemon-reload
    run systemctl enable --now rf-campania-record.service
    ;;
  liveyourdre2)
    install_unit rf-campania-pull.service
    install_unit rf-campania-pull.timer
    install_unit rf-campania-oracle.service
    install_unit rf-campania-oracle.timer
    run systemctl daemon-reload
    run systemctl enable --now rf-campania-pull.timer rf-campania-oracle.timer
    ;;
  *)
    if [ "$ALL" = 1 ]; then
      for u in rf-campania-record.service rf-campania-pull.service \
               rf-campania-pull.timer rf-campania-oracle.service \
               rf-campania-oracle.timer; do install_unit "$u"; done
      run systemctl daemon-reload
    else
      echo "Host no reconocido (${HOST}); usa --all si realmente corresponde." >&2
      exit 3
    fi
    ;;
esac

if [ "$DRY" = 1 ]; then
  echo "(dry-run) no se ha cambiado nada."
else
  echo "==> estado:"
  systemctl --no-pager --full status rf-campania-record.service 2>/dev/null | head -6 || true
  systemctl list-timers --no-pager 'rf-campania-*' 2>/dev/null || true
fi
