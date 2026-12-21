#!/usr/bin/env bash
# =============================================================================
# smoke_v44.sh — verificacion post-deploy de solo lectura (V4.4 U08.01, V4.5 F00.04).
#
# Verifica que el SHA de `main` esta desplegado en AMBOS locales (laboral/mail
# por SSH y personal/ojos en el checkout local) y que los servicios
# OBLIGATORIOS segun el ROL de cada instancia estan activos. No modifica nada.
# Escribe un informe fuera de git en /root/.opencode/rf-v45-run/smoke-last.txt
# (y copia en rf-v44-run si existe).
#
# Sale con codigo != 0 ante:
#   - SHA de main indeterminado o incorrecto en cualquier instancia;
#   - imposibilidad de verificar el despliegue obligatorio (host/SSH caido);
#   - motor requerido inactivo (respetando el standby intencionado de ojos);
#   - ausencia de una comprobacion obligatoria.
# La ausencia momentanea de personas o cobertura NO provoca fallo.
# =============================================================================
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIR}/.env"
REPORT_DIR="/root/.opencode/rf-v45-run"
mkdir -p "$REPORT_DIR" 2>/dev/null || true
REPORT="${REPORT_DIR}/smoke-last.txt"
: > "$REPORT" 2>/dev/null || true

env_get() {
    local k="$1" d="${2:-}" v=""
    v="${!k:-}"
    if [ -z "$v" ] && [ -f "$ENV_FILE" ]; then
        v="$(grep -m1 "^${k}=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
    fi
    printf '%s' "${v:-$d}"
}

log() { echo "$*" | tee -a "$REPORT"; }

MAIN_SHA="$(git -C "$DIR" rev-parse main 2>/dev/null || true)"
LOCAL_SHA="$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)"
log "smoke_v44 $(date -u +%Y-%m-%dT%H:%M:%SZ)"
log "main=$MAIN_SHA"
log "local(ojos)=$LOCAL_SHA"

FAIL=0
CHECKS=0

fail() { FAIL=1; log "[smoke] FAIL $*"; }

require_active() {  # $1=prefijo  $2..=servicios
    local pfx="$1"; shift
    for s in "$@"; do
        CHECKS=$((CHECKS+1))
        local st
        st="$(systemctl is-active "$s" 2>/dev/null || true)"
        log "[smoke] $pfx $s=$st (requerido)"
        if [ "$st" != "active" ]; then
            fail "$pfx servicio requerido inactivo: $s ($st)"
        fi
    done
}

# --- SHA obligatorio --------------------------------------------------------
if [ -z "$MAIN_SHA" ]; then
    fail "no se pudo determinar el SHA de main"
fi
if [ -z "$LOCAL_SHA" ]; then
    fail "no se pudo determinar el SHA local (ojos)"
elif [ -n "$MAIN_SHA" ] && [ "$LOCAL_SHA" != "$MAIN_SHA" ]; then
    fail "ojos: HEAD local ($LOCAL_SHA) != main ($MAIN_SHA)"
else
    CHECKS=$((CHECKS+1))
fi

# --- ojos (local, rol personal: pipeline clasico + MJPEG) -------------------
# rf-stream / rf-stream-viavalentia estan en STANDBY por diseno en ojos.
for s in rf-stream rf-stream-viavalentia; do
    st="$(systemctl is-active "$s" 2>/dev/null || true)"
    log "[smoke] ojos $s=$st (standby por diseno, no exigido)"
done

OJO_CAPT_EN="$(systemctl is-enabled rf-capturador 2>/dev/null || true)"
OJO_CAPT_AC="$(systemctl is-active rf-capturador 2>/dev/null || true)"
if [ "$OJO_CAPT_EN" = "disabled" ] && [ "$OJO_CAPT_AC" != "active" ]; then
    # Motor en standby intencionado: solo rf-live es obligatorio.
    log "[smoke] ojos motor en standby intencionado (rf-capturador disabled+inactive)"
    require_active "ojos" rf-live
else
    require_active "ojos" rf-capturador rf-detector rf-clasificador \
        rf-clasificador-serve rf-photo rf-pipeline rf-live rf-vinculador
fi

# --- mail (prod por SSH, rol laboral: pipeline stream) ----------------------
SSH=()
PROD_HOST="$(env_get RF_PROD_HOST)"
PROD_USER="$(env_get RF_PROD_SSH_USER root)"
PROD_PASS="$(env_get RF_PROD_SSH_PASS)"
PROD_PORT="$(env_get RF_PROD_SSH_PORT 22)"
PROD_PATH="$(env_get RF_PROD_PATH /root/reconocimientoFacial)"
if [ -z "$PROD_HOST" ] || ! command -v ssh >/dev/null 2>&1; then
    fail "mail: sin RF_PROD_HOST o ssh: despliegue obligatorio NO verificable"
elif [ -n "$PROD_PASS" ] && ! command -v sshpass >/dev/null 2>&1; then
    fail "mail: sshpass no disponible: despliegue obligatorio NO verificable"
else
    SSH_BASE=(ssh -p "$PROD_PORT" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "${PROD_USER}@${PROD_HOST}")
    if [ -n "$PROD_PASS" ]; then
        SSH=(sshpass -p "$PROD_PASS" "${SSH_BASE[@]}")
    else
        SSH=("${SSH_BASE[@]}")
    fi
    PROD_SHA="$("${SSH[@]}" "git -C '$PROD_PATH' rev-parse HEAD 2>/dev/null" 2>/dev/null || true)"
    log "[smoke] mail HEAD=$PROD_SHA"
    if [ -z "$PROD_SHA" ]; then
        fail "mail: host inaccesible o SHA ilegible (verificacion obligatoria)"
    elif [ -n "$MAIN_SHA" ] && [ "$PROD_SHA" != "$MAIN_SHA" ]; then
        fail "mail: HEAD prod ($PROD_SHA) != main ($MAIN_SHA)"
    else
        CHECKS=$((CHECKS+1))
    fi
    # Servicios obligatorios de laboral (pipeline stream).
    for s in rf-stream rf-stream-viavalentia rf-clasificador rf-photo rf-live; do
        CHECKS=$((CHECKS+1))
        st="$("${SSH[@]}" "systemctl is-active '$s' 2>/dev/null || true" 2>/dev/null || true)"
        log "[smoke] mail $s=$st (requerido)"
        if [ "$st" != "active" ]; then
            fail "mail servicio requerido inactivo: $s ($st)"
        fi
    done
fi

# --- V4.5 F10: monitorizacion automatica (housekeeping en ambas instancias) --
CHECKS=$((CHECKS+1))
MON_LOCAL="$(systemctl is-active rf-v45-metrics.timer 2>/dev/null || true)"
log "[smoke] ojos rf-v45-metrics.timer=$MON_LOCAL (requerido)"
if [ "$MON_LOCAL" != "active" ]; then
    fail "ojos: monitorizacion rf-v45-metrics.timer no activa ($MON_LOCAL)"
fi
if [ "${#SSH[@]}" -gt 0 ]; then
    CHECKS=$((CHECKS+1))
    MON_MAIL="$("${SSH[@]}" "systemctl is-active rf-v45-metrics.timer 2>/dev/null || true" 2>/dev/null || true)"
    log "[smoke] mail rf-v45-metrics.timer=$MON_MAIL (requerido)"
    if [ "$MON_MAIL" != "active" ]; then
        fail "mail: monitorizacion rf-v45-metrics.timer no activa ($MON_MAIL)"
    fi
fi

# --- V4.5 F09: configuracion efectiva de flags (informativo, no bloquea) ----
CFG_PY='from motor.core.config import Config; c=Config.from_env("."); print(" ".join(k+"="+str(int(bool(getattr(c,k,None)))) for k in ("purity_quarantine_veto","merge_impure_dst_guard","merge_side_moving","hq_identity_assist","hq_assist_shadow","merge_singleton_same_cam")))'
CFG_OJOS="$(cd "$DIR" && python3 -c "$CFG_PY" 2>/dev/null || true)"
log "[smoke] ojos flags_efectivos: ${CFG_OJOS:-no_verificado}"
if [ "${#SSH[@]}" -gt 0 ]; then
    CFG_MAIL="$("${SSH[@]}" "cd '$PROD_PATH' && python3 -c '$CFG_PY' 2>/dev/null || true" 2>/dev/null || true)"
    log "[smoke] mail flags_efectivos: ${CFG_MAIL:-no_verificado}"
fi

# --- cobertura obligatoria --------------------------------------------------
if [ "$CHECKS" -lt 3 ]; then
    fail "comprobaciones obligatorias insuficientes ($CHECKS)"
fi

# --- baseline de solo lectura (mejor esfuerzo, no bloquea) ------------------
PYBIN="$DIR/motor/venv/bin/python"
[ -x "$PYBIN" ] || PYBIN="python3"
if [ -f "$DIR/motor/audit/capture_baseline.py" ]; then
    ( cd "$DIR" && timeout 90 "$PYBIN" -m motor.audit.capture_baseline \
        --ruta . --iteraciones 1 --json ) > "$REPORT_DIR/baseline-ojos.json" 2>/dev/null || true
    log "[smoke] baseline ojos -> $REPORT_DIR/baseline-ojos.json"
fi
if [ "${#SSH[@]}" -gt 0 ]; then
    "${SSH[@]}" "cd '$PROD_PATH' && (motor/venv/bin/python -m motor.audit.capture_baseline --ruta . --iteraciones 1 --json 2>/dev/null || python3 -m motor.audit.capture_baseline --ruta . --iteraciones 1 --json 2>/dev/null || true)" > "$REPORT_DIR/baseline-mail.json" 2>/dev/null || true
    log "[smoke] baseline mail -> $REPORT_DIR/baseline-mail.json"
fi

if [ -d /root/.opencode/rf-v44-run ]; then
    cp -f "$REPORT" /root/.opencode/rf-v44-run/smoke-last.txt 2>/dev/null || true
fi
log "[smoke] resultado: $([ "$FAIL" -eq 0 ] && echo OK || echo FAIL) chequeos=$CHECKS"
exit "$FAIL"
