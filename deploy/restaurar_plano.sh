#!/usr/bin/env bash
# =============================================================================
# restaurar_plano.sh — recupera el último plano versionado de un local.
#
# Uso:
#   bash deploy/restaurar_plano.sh <local_id> [--apply]
#
# Sin --apply solo muestra qué archivo restauraría (dry-run).
#
# Reglas de seguridad:
#   - Nunca sobrescribe un plano vivo existente (plano_<id>.{jpg,jpeg,png,bmp}
#     o plano_dibujo_<id>.png).
#   - Recupera SOLO archivos cuyo nombre corresponde al mismo local_id.
#   - Escoge el blob más reciente que exista en la historia de git.
# =============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLANOS="$DIR/admin/pages/config/planos"

LOCAL_ID="${1:-}"
APPLY=0
[ "${2:-}" = "--apply" ] && APPLY=1

if ! [[ "$LOCAL_ID" =~ ^[0-9]+$ ]] || [ "$LOCAL_ID" -le 0 ]; then
    echo "Uso: bash deploy/restaurar_plano.sh <local_id> [--apply]" >&2
    exit 2
fi

# ¿Ya hay un plano vivo? Entonces no tocamos nada.
for ext in jpg jpeg png bmp; do
    if [ -f "$PLANOS/plano_${LOCAL_ID}.${ext}" ]; then
        echo "[plano] ya existe admin/pages/config/planos/plano_${LOCAL_ID}.${ext}: no se restaura."
        exit 0
    fi
done
if [ -f "$PLANOS/plano_dibujo_${LOCAL_ID}.png" ]; then
    echo "[plano] ya existe admin/pages/config/planos/plano_dibujo_${LOCAL_ID}.png: no se restaura."
    exit 0
fi

CANDIDATOS="$(git -C "$DIR" log --all --pretty=format: --name-only --diff-filter=AM -- "admin/pages/config/planos/plano_${LOCAL_ID}.*" | grep -E "^admin/pages/config/planos/plano_${LOCAL_ID}\.(jpg|jpeg|png|bmp)$" | awk '!seen[$0]++' || true)"

if [ -z "$CANDIDATOS" ]; then
    echo "[plano] no hay plano versionado para el local ${LOCAL_ID}." >&2
    exit 1
fi

# Elegir el candidato presente en la revisión más reciente.
ELEGIDO=""
for f in $CANDIDATOS; do
    if git -C "$DIR" cat-file -e "HEAD:$f" 2>/dev/null; then
        ELEGIDO="$f"; break
    fi
done
if [ -z "$ELEGIDO" ]; then
    # No está en HEAD: buscar el commit más reciente que lo contenga.
    for f in $CANDIDATOS; do
        COMMIT="$(git -C "$DIR" log --all -1 --pretty=format:%H -- "$f" || true)"
        if [ -n "$COMMIT" ]; then
            ELEGIDO="$f"; REV="$COMMIT"; break
        fi
    done
else
    REV="HEAD"
fi

if [ -z "${ELEGIDO:-}" ]; then
    echo "[plano] no se pudo resolver ningún blob para el local ${LOCAL_ID}." >&2
    exit 1
fi
REV="${REV:-HEAD}"

echo "[plano] candidato: $ELEGIDO (rev ${REV:0:10})"
mkdir -p "$PLANOS"
DEST="$DIR/$ELEGIDO"

if [ "$APPLY" = 0 ]; then
    echo "[plano] dry-run. Para restaurar: bash deploy/restaurar_plano.sh ${LOCAL_ID} --apply"
    exit 0
fi

TMP="${DEST}.restore.tmp"
if git -C "$DIR" show "${REV}:${ELEGIDO}" > "$TMP" 2>/dev/null && [ -s "$TMP" ]; then
    mv "$TMP" "$DEST"
    chmod 0644 "$DEST"
    echo "[plano] restaurado -> $ELEGIDO"
else
    rm -f "$TMP"
    echo "[plano] ERROR restaurando $ELEGIDO" >&2
    exit 1
fi
