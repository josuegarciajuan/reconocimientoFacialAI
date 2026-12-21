#!/usr/bin/env bash
# =============================================================================
# smoke_v44.sh — verificacion post-deploy de solo lectura (V4.4 U08.01).
#
# Verifica que el SHA de `main` esta desplegado en AMBOS locales (laboral/mail
# por SSH y personal/ojos en el checkout local) y reporta el estado de los
# servicios del motor. No modifica nada. Escribe un informe fuera de git en
# /root/.opencode/rf-v44-run/smoke-last.txt (si el directorio existe).
#
# Sale con codigo != 0 SOLO si un host accesible tiene un SHA distinto de main
# (un host inaccesible se reporta como WARN, no bloquea el cierre del workflow).
# =============================================================================
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIR}/.env"
REPORT_DIR="/root/.opencode/rf-v44-run"
mkdir -p "$REPORT_DIR" 2>/dev/null || true
REPORT="${REPORT_DIR}/smoke-last.txt"

env_get() {
    local k="$1" d="${2:-}" v=""
    v="${!k:-}"
    if [ -z "$v" ] && [ -f "$ENV_FILE" ]; then
        v="$(grep -m1 "^${k}=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
    fi
    printf '%s' "${v:-$d}"
}

MAIN_SHA="$(git -C "$DIR" rev-parse main 2>/dev/null || true)"
LOCAL_SHA="$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)"
{
    echo "smoke_v44 $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "main=$MAIN_SHA"
    echo "local(ojos)=$LOCAL_SHA"
} | tee "$REPORT"

FAIL=0
# --- ojos (local) ---
if [ -n "$MAIN_SHA" ] && [ "$LOCAL_SHA" != "$MAIN_SHA" ]; then
    echo "[smoke] FAIL ojos: HEAD local != main" | tee -a "$REPORT"
    FAIL=1
fi
SVCS="rf-stream rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-photo rf-pipeline"
if command -v systemctl >/dev/null 2>&1; then
    for s in $SVCS; do
        st="$(systemctl is-active "$s" 2>/dev/null || true)"
        echo "[smoke] ojos $s=$st" >> "$REPORT"
    done
fi

# --- mail (prod por SSH) ---
SSH=()
PROD_HOST="$(env_get RF_PROD_HOST)"
PROD_USER="$(env_get RF_PROD_SSH_USER root)"
PROD_PASS="$(env_get RF_PROD_SSH_PASS)"
PROD_PORT="$(env_get RF_PROD_SSH_PORT 22)"
PROD_PATH="$(env_get RF_PROD_PATH /root/reconocimientoFacial)"
if [ -n "$PROD_HOST" ] && command -v ssh >/dev/null 2>&1; then
    SSH_BASE=(ssh -p "$PROD_PORT" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "${PROD_USER}@${PROD_HOST}")
    if [ -n "$PROD_PASS" ]; then
        if command -v sshpass >/dev/null 2>&1; then
            SSH=(sshpass -p "$PROD_PASS" "${SSH_BASE[@]}")
        else
            SSH=()
        fi
    else
        SSH=("${SSH_BASE[@]}")
    fi
    if [ "${#SSH[@]}" -gt 0 ]; then
        PROD_SHA="$("${SSH[@]}" "git -C '$PROD_PATH' rev-parse HEAD 2>/dev/null" 2>/dev/null || true)"
        echo "[smoke] mail HEAD=$PROD_SHA" | tee -a "$REPORT"
        if [ -n "$PROD_SHA" ] && [ -n "$MAIN_SHA" ] && [ "$PROD_SHA" != "$MAIN_SHA" ]; then
            echo "[smoke] FAIL mail: HEAD prod != main" | tee -a "$REPORT"
            FAIL=1
        elif [ -z "$PROD_SHA" ]; then
            echo "[smoke] WARN mail: host inaccesible (no se pudo leer SHA)" | tee -a "$REPORT"
        fi
        for s in $SVCS; do
            st="$("${SSH[@]}" "systemctl is-active '$s' 2>/dev/null || true" 2>/dev/null || true)"
            echo "[smoke] mail $s=$st" >> "$REPORT"
        done
    else
        echo "[smoke] WARN mail: sshpass no disponible" | tee -a "$REPORT"
    fi
else
    echo "[smoke] WARN mail: sin RF_PROD_HOST o ssh (host no verificado)" | tee -a "$REPORT"
fi

# --- U00.01: linea base de solo lectura (mejor esfuerzo, no bloquea) ---------
PYBIN="$DIR/motor/venv/bin/python"
[ -x "$PYBIN" ] || PYBIN="python3"
if [ -f "$DIR/motor/audit/capture_baseline.py" ]; then
    ( cd "$DIR" && timeout 90 "$PYBIN" -m motor.audit.capture_baseline \
        --ruta . --iteraciones 1 --json ) > "$REPORT_DIR/U00-ojos.json" 2>/dev/null || true
    echo "[smoke] baseline ojos -> $REPORT_DIR/U00-ojos.json" >> "$REPORT"
fi
if [ "${#SSH[@]}" -gt 0 ]; then
    "${SSH[@]}" "cd '$PROD_PATH' && (motor/venv/bin/python -m motor.audit.capture_baseline --ruta . --iteraciones 1 --json 2>/dev/null || python3 -m motor.audit.capture_baseline --ruta . --iteraciones 1 --json 2>/dev/null || true)" > "$REPORT_DIR/U00-mail.json" 2>/dev/null || true
    echo "[smoke] baseline mail -> $REPORT_DIR/U00-mail.json" >> "$REPORT"
fi

exit "$FAIL"
