#!/usr/bin/env bash
#
# Correcciones manuales de identidad del panel: unir / mover fotos / deshacer.
#
# Wrapper root para el panel web (www-data), autorizado por la regla sudoers
# /etc/sudoers.d/rf-identidad. Los datos que toca el CLI (face_enc_v2,
# identity_evidence, motor/backups, motor/caras, motor/portraits) son de root:
# ejecutado como www-data fallaría con EACCES al preparar la copia de seguridad.
#
# La ruta del proyecto es FIJA: si el llamador pasa su propio --ruta, el nuestro
# va al final y argparse se queda con el último.
#
# Uso: sudo deploy/rf_identidad.sh <unir|mover|deshacer|encodings> ...

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"

cmd="${1:-}"
case "$cmd" in
    unir|mover|deshacer|encodings) ;;
    *)
        printf '{"ok": false, "error": "subcomando no permitido"}\n'
        exit 2
        ;;
esac

exec "${PROYECTO}/motor/venv/bin/python" "${PROYECTO}/motor/identidad_manual.py" \
    "$@" --ruta "${PROYECTO}"
