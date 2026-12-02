#!/usr/bin/env bash
# =============================================================================
# stream_consolidate.sh — reconciliación manual de identidades (rollback).
#
# La consolidación es automática (hilo del runner). Esta envoltura existe para
# el operador: listar pares candidatos, aplicarlos o deshacer una ejecución.
# No duplica lógica: delega en motor/reagrupar.py, que ya fusiona con
# merge_undoable y snapshot reversible.
#
# Uso:
#   bash deploy/stream_consolidate.sh list   [--local N]
#   bash deploy/stream_consolidate.sh apply  [--local N]
#   bash deploy/stream_consolidate.sh undo motor/backups/<ts>_reagrupar
# =============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACCION="${1:-list}"
shift || true

LOCAL=1
REST=()
while [ $# -gt 0 ]; do
    case "$1" in
        --local) LOCAL="$2"; shift ;;
        *) REST+=("$1") ;;
    esac
    shift
done

PY="${DIR}/motor/venv/bin/python"
[ -x "$PY" ] || PY=python3

cd "$DIR"
case "$ACCION" in
    list)
        "$PY" motor/reagrupar.py --local "$LOCAL" "${REST[@]}"
        ;;
    apply)
        "$PY" motor/reagrupar.py --local "$LOCAL" --apply "${REST[@]}"
        ;;
    undo)
        BACKUP="${REST[0]:-}"
        if [ -z "$BACKUP" ]; then
            echo "ERROR: indica el backup: undo motor/backups/<ts>_reagrupar" >&2
            exit 2
        fi
        "$PY" motor/reagrupar.py --local "$LOCAL" --rollback "$BACKUP"
        ;;
    *)
        echo "ERROR: acción debe ser list | apply | undo" >&2
        exit 2
        ;;
esac
