#!/usr/bin/env bash
# =============================================================================
# deploy_prod.sh — Aplica `main` en el servidor de producción por SSH.
#
# Flujo (ver docs/specs/14-flujo-despliegue-dev-prod.md):
#   1. `git pull --ff-only origin main` en producción.
#   2. Gate de sintaxis (php -l / py_compile) sobre lo cambiado.
#   3. Si cambian units -> reinstala systemd; si cambia requirements -> pip install;
#      si cambia deploy/apache -> reinstala el vhost del panel.
#   4. Reinicia SOLO los servicios afectados por el diff (o todos con --all).
#   5. Verifica salud y reporta.
#
# Configuración en `.env` del proyecto (NUNCA versionado):
#   RF_PROD_HOST=194.233.67.64
#   RF_PROD_SSH_USER=root
#   RF_PROD_SSH_PASS=...
#   RF_PROD_SSH_PORT=22                        (opcional)
#   RF_PROD_PATH=/root/reconocimientoFacial    (opcional)
#
# Uso:
#   bash deploy/deploy_prod.sh [--all] [--no-restart] [--dry-run]
#                              [--host H] [--path P]
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"

# --- flags -------------------------------------------------------------------
ALL=0; NO_RESTART=0; DRY_RUN=0
HOST_OVERRIDE=""; PATH_OVERRIDE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --all) ALL=1 ;;
        --no-restart|--pull-only) NO_RESTART=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --host) HOST_OVERRIDE="${2:-}"; shift ;;
        --path) PATH_OVERRIDE="${2:-}"; shift ;;
        -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
        *) echo "Flag desconocida: $1" >&2; exit 2 ;;
    esac
    shift
done

# --- configuración (.env o entorno) -----------------------------------------
ENV_FILE="${PROYECTO}/.env"
env_get() {
    local k="$1" d="${2:-}" v=""
    v="${!k:-}"
    if [ -z "$v" ] && [ -f "$ENV_FILE" ]; then
        v="$(grep -m1 "^${k}=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
    fi
    printf '%s' "${v:-$d}"
}
PROD_HOST="${HOST_OVERRIDE:-$(env_get RF_PROD_HOST)}"
PROD_USER="$(env_get RF_PROD_SSH_USER root)"
PROD_PASS="$(env_get RF_PROD_SSH_PASS)"
PROD_PORT="$(env_get RF_PROD_SSH_PORT 22)"
PROD_PATH="${PATH_OVERRIDE:-$(env_get RF_PROD_PATH /root/reconocimientoFacial)}"

if [ "$DRY_RUN" != 1 ] && [ -z "$PROD_HOST" ]; then
    echo "ERROR: RF_PROD_HOST no configurado. Añádelo a ${ENV_FILE}:" >&2
    echo "       RF_PROD_HOST=194.233.67.64" >&2
    echo "       RF_PROD_SSH_USER=root" >&2
    echo "       RF_PROD_SSH_PASS=..." >&2
    exit 2
fi

SSH_BASE=(ssh -p "$PROD_PORT" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 "${PROD_USER}@${PROD_HOST}")
if [ -n "$PROD_PASS" ]; then
    if [ "$DRY_RUN" != 1 ] && ! command -v sshpass >/dev/null 2>&1; then
        echo "ERROR: sshpass no instalado y RF_PROD_SSH_PASS definido." >&2
        exit 2
    fi
    SSH=("sshpass" "-p" "$PROD_PASS" "${SSH_BASE[@]}")
else
    SSH=("${SSH_BASE[@]}")
fi

# --- script remoto -----------------------------------------------------------
REMOTE_SCRIPT="$(cat <<'REMOTE'
set -euo pipefail
cd "__PROD_PATH__"
ROLE="laboral"
ALL=__ALL__; NO_RESTART=__NO_RESTART__
ALL_SERVICES="rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-photo rf-pipeline rf-stream rf-stream-viavalentia"

# Directorio runtime de snapshots (Live + trazador). Gitignored: debe existir y
# ser escribible por el proceso web (www-data) aunque no haya cambios de código.
mkdir -p admin/fotos_camara
chown www-data:www-data admin/fotos_camara 2>/dev/null || true
chmod 775 admin/fotos_camara

# Directorio de planos: además de la imagen subida y el croquis, guarda la maqueta
# 3D (plano3d_<local>.json), su estado de generación y el historial. El proceso web
# debe poder escribir ahí (subir plano, generar 3D, guardar JSON).
mkdir -p admin/pages/config/planos/historial
chgrp www-data admin/pages/config/planos admin/pages/config/planos/historial 2>/dev/null || true
chmod 775 admin/pages/config/planos admin/pages/config/planos/historial

OLD=$(git rev-parse HEAD)
echo "[deploy] HEAD antes:  ${OLD:0:7}"
git fetch --quiet origin main
git pull --ff-only origin main
NEW=$(git rev-parse HEAD)
echo "[deploy] HEAD despues: ${NEW:0:7}"
# V4.6 F02/A01: marcador fuera de git del ultimo despliegue aplicado.
# (Se carga DESPUES del pull: el helper puede venir en el propio commit.)
. ./deploy/rf_deploy_marker.sh
MARKER_SHA="$(rf_marker_get "$ROLE" sha || true)"
MARKER_VALID=0
if [ -n "$MARKER_SHA" ] && git cat-file -e "${MARKER_SHA}^{commit}" 2>/dev/null; then
    MARKER_VALID=1
fi
DEPLOY_STALE="$(rf_deploy_stale "$MARKER_SHA" "$NEW")"
CHANGED=""
if [ "$OLD" != "$NEW" ]; then
    CHANGED="$(git diff --name-only "$OLD" "$NEW")"
fi
# V4.12: si el marcador es válido, el diff se toma SIEMPRE desde el último
# despliegue confirmado (no solo cuando OLD==NEW). Así un despliegue anterior
# fallido a medias no deja servicios con código viejo sin detectar.
if [ "$DEPLOY_STALE" = "1" ] && [ "$MARKER_VALID" = "1" ]; then
    CHANGED="$(git diff --name-only "$MARKER_SHA" "$NEW" 2>/dev/null || true)"
fi
CHANGED_NONEMPTY=0; [ -n "$CHANGED" ] && CHANGED_NONEMPTY=1
# No hay diff fiable (workflow ya integro main y el marcador es antiguo o
# inexistente): reiniciar todos los servicios activos gestionados.
FORCE_ALL="$(rf_deploy_force_all_needed "$MARKER_SHA" "$NEW" "$CHANGED_NONEMPTY" "$MARKER_VALID")"
# V4.12: con diff FIABLE (cambios conocidos entre el marcador y main) se
# reinicia SOLO lo afectado. Antes cualquier SHA nuevo reiniciaba TODOS los
# procesos del motor: un cambio solo de panel (30-dic 11:38) paro y relanzo
# rf-stream y viavalentia (~25 reinicios del motor el 29-dic), perdiendo
# sesiones en memoria en cada uno. Sin diff fiable (marker invalido, cambios
# desconocidos) se mantiene el reinicio total de seguridad.
if [ "$DEPLOY_STALE" = "1" ] && { [ "$CHANGED_NONEMPTY" = "0" ] || [ "$MARKER_VALID" != "1" ]; }; then
    FORCE_ALL=1
fi
if [ "$OLD" = "$NEW" ] && [ "$DEPLOY_STALE" = 0 ]; then
    echo "[deploy] sin cambios en produccion ($NEW)."
    exit 0
fi
if [ "$DEPLOY_STALE" = 1 ]; then
    echo "[deploy] marcador=${MARKER_SHA:0:7} != main=${NEW:0:7} -> despliegue real forzado (force_all=$FORCE_ALL)"
fi
echo "[deploy] ficheros cambiados: $(printf '%s\n' "$CHANGED" | grep -c . || true)"

# ¿Motor deliberadamente en standby? (capturador disabled + inactive)
# Evita que un deploy reactive rf: ni timers, ni clasificador-serve, ni daemons.
# En ojos se usa el mismo criterio (ver deploy/ojos/deploy_ojos.sh): standby
# cuando el capturador está disabled+inactive.
STANDBY=0
if ! systemctl is-enabled --quiet rf-capturador 2>/dev/null && ! systemctl is-active --quiet rf-capturador 2>/dev/null; then
    STANDBY=1
    echo "[deploy] rf-capturador disabled+inactive -> motor en standby"
fi

# Prerrequisitos de runtime (no versionados).
mkdir -p aux motor/logs libs/threads_files_aux admin/caras_procesadas && chmod 777 libs/threads_files_aux
if [ -f .env ]; then
    chown root:www-data .env 2>/dev/null || true
    chmod 640 .env 2>/dev/null || true
fi


units_missing() {
    # V4.5: alguna unit gestionada por el instalador no está copiada a
    # /etc/systemd/system (p. ej. el commit lo integró el workflow y este
    # checkout ya no ve diff, pero la unit nueva falta). Idempotente.
    local tok ext f
    for tok in $(sed -n 's/^[A-Z_]*=(\(.*\))/\1/p' "./deploy/install_services.sh" | grep -oE 'rf-[a-z0-9-]+'); do
        for ext in service timer; do
            [ -f "./deploy/systemd/$tok.$ext" ] || continue
            f="/etc/systemd/system/$tok.$ext"
            [ -f "$f" ] || { echo "$tok.$ext"; return 0; }
        done
    done
}

# Units systemd / instalador (drop-ins de memoria, dirs runtime, .env perms).
if printf '%s\n' "$CHANGED" | grep -qE '^(deploy/systemd/|deploy/install_services\.sh$)' \
        || [ -n "$(units_missing)" ]; then
    echo "[deploy] units/instalador cambiados o unit ausente -> reinstalando systemd"
    bash deploy/install_services.sh >/dev/null
    systemctl daemon-reload
    # Timers one-shot: enable --now es idempotente y asegura que un timer nuevo
    # (p. ej. rf-reprocesa, spec 17) quede armado aunque el instalador no lo arranque.
    if [ "$STANDBY" = 0 ]; then
        systemctl enable --now rf-calibra.timer rf-vigilar-deriva.timer rf-reprocesa.timer rf-reten-backups.timer 2>/dev/null || true
        systemctl enable --now rf-watchdog.timer 2>/dev/null || true
        systemctl enable --now rf-clasificador-serve 2>/dev/null || true
    else
        # Housekeeping (no motor): la retención de backups sigue armada.
        systemctl enable --now rf-reten-backups.timer 2>/dev/null || true
        echo "[deploy] standby: no se rearman timers de motor ni rf-clasificador-serve"
    fi
fi

# Vhost Apache del panel.
if printf '%s\n' "$CHANGED" | grep -qE '^deploy/apache/'; then
    echo "[deploy] vhost cambiado -> reinstalando Apache"
    bash deploy/install_apache.sh
fi

# Control de encendido/apagado del motor (script + regla sudoers para www-data).
if printf '%s\n' "$CHANGED" | grep -qE '^deploy/(sudoers/|rf_power\.sh$|install_power_ctl\.sh$)'; then
    echo "[deploy] control de encendido cambiado -> reinstalando rf-power (sudoers)"
    bash deploy/install_power_ctl.sh
fi

# Correcciones manuales de identidad (unir/mover/deshacer): wrapper + sudoers
# para www-data (los datos de identidad son de root y el panel corre como www-data).
if printf '%s\n' "$CHANGED" | grep -qE '^deploy/(sudoers/rf-identidad$|rf_identidad\.sh$|install_identity_ctl\.sh$)' \
        || [ ! -f /etc/sudoers.d/rf-identidad ]; then
    echo "[deploy] correcciones manuales de identidad -> instalando wrapper (sudoers)"
    bash deploy/install_identity_ctl.sh
fi

# Dependencias Python.
if printf '%s\n' "$CHANGED" | grep -qE '^motor/requirements\.txt$'; then
    echo "[deploy] requirements.txt cambiado -> pip install"
    motor/venv/bin/pip install -r motor/requirements.txt
fi

# Gate de sintaxis antes de tocar servicios.
FAIL=0
while IFS= read -r f; do
    [ -z "$f" ] && continue
    [ -f "$f" ] || continue
    case "$f" in
        *.php) php -l "$f" >/dev/null 2>&1 || { echo "[deploy] SYNTAX ERROR PHP: $f"; FAIL=1; } ;;
        *.py)  motor/venv/bin/python -m py_compile "$f" >/dev/null 2>&1 || { echo "[deploy] SYNTAX ERROR PY:  $f"; FAIL=1; } ;;
    esac
done <<< "$CHANGED"

# Timers de one-shots (calibración / vigilancia de deriva).
if printf '%s\n' "$CHANGED" | grep -qE '^motor/(calibrar|vigilar_deriva)\.py$'; then
    if [ "$STANDBY" = 0 ]; then
        echo "[deploy] one-shots cambiados -> rearmando timers"
        systemctl restart rf-calibra.timer rf-vigilar-deriva.timer 2>/dev/null || true
    else
        echo "[deploy] standby: one-shots cambiados, timers no rearmados"
    fi
fi

# Migraciones SQL pendientes: SOLO los ficheros NUEVOS (--diff-filter=A).
# Los sql/ históricos no son re-ejecutables (p. ej. CREATE TRIGGER exige SUPER
# con binary logging); una migración nueva debe ser idempotente.
ADDED_SQL="$(git diff --diff-filter=A --name-only "$OLD" "$NEW" | grep -E '^sql/.*\.sql$' || true)"
if [ -n "$ADDED_SQL" ]; then
    echo "[deploy] migraciones SQL nuevas -> aplicando"
    set -a; [ -f .env ] && . ./.env; set +a
    DBNAME="${RF_DB_NAME:-reconocimientofacial}"
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        [ -f "$f" ] || continue
        echo "[deploy]   mysql < $f"
        if [ -n "${RF_DB_PASS:-}" ]; then
            mysql -u"${RF_DB_USER:-root}" -p"$RF_DB_PASS" -h"${RF_DB_HOST:-localhost}" "$DBNAME" < "$f" \
                || { echo "[deploy] SQL ERROR: $f"; FAIL=1; }
        else
            mysql -u"${RF_DB_USER:-root}" -h"${RF_DB_HOST:-localhost}" "$DBNAME" < "$f" \
                || { echo "[deploy] SQL ERROR: $f"; FAIL=1; }
        fi
    done <<< "$ADDED_SQL"
fi

if [ "$NO_RESTART" = 1 ]; then
    echo "[deploy] --no-restart: codigo aplicado sin reiniciar servicios."
    exit 0
fi
if [ "$FAIL" = 1 ]; then
    echo "[deploy] ABORTADO: errores de sintaxis; NO se reinician servicios."
    exit 3
fi

# Mapa diff -> servicios.
SVC=""
want() { if printf '%s\n' "$CHANGED" | grep -qE "$1"; then SVC="$SVC $2"; fi; }
want '^(capturador\.php|motor/guarda_movimientosV3\.py)$' 'rf-capturador'
want '^(detector\.php|motor/procesa_video\.py|motor/archiva_video\.py|motor/cruces\.py|motor/clasificador\.py)$' 'rf-detector'
want '^(motor/clasificador\.py|motor/clasificador_bridge\.py|motor/clasificador_pool\.py|motor/clasificador_queue\.py)$' 'rf-clasificador-serve'
want '^clasificadorV2\.php$' 'rf-clasificador'
want '^(conciliador\.php|libs/conciliador\.php)$' 'rf-conciliador'
want '^(vinculador\.php|libs/vinculos\.php)$' 'rf-vinculador'
want '^(alarmador\.php|libs/alarmas\.php)$' 'rf-alarmador'
want '^(procesos_panel_control\.php|motor/pose\.py)$' 'rf-panel-control'
want '^live/' 'rf-live'
want '^motor/photo_worker\.py$' 'rf-photo'
want '^motor/(pipeline_service|pipeline_dispatcher|pipeline_collector|pipeline_reconcile)\.py$' 'rf-pipeline'
# Pipeline de stream: un cambio en sus módulos DEBE reiniciar rf-stream (si no,
# el proceso sigue con el código viejo hasta el siguiente reinicio manual).
want '^motor/(stream_runner|stream_inference_worker|stream_camera_worker|stream_service|local_publication_sink|evidence_clip_writer|consolidar_nacidos)\.py$' 'rf-stream rf-stream-viavalentia'
# Captura/métricas/aislamiento: afectan a AMBOS runners de stream (local 1 y
# viavalentia usan el mismo módulo; antes solo se reiniciaba rf-stream y el
# otro local seguía con el código viejo).
want '^motor/(stream_capture_isolated|stream_capture_metrics)\.py$' 'rf-stream rf-stream-viavalentia'
want '^motor/core/(stream_capture|stream_health)\.py$' 'rf-stream'
# El detector de cruces es compartido por el pipeline clásico y el stream.
want '^motor/cruces\.py$' 'rf-stream'
# Cambios transversales -> todos los daemons (core compartido, db, config, units, apache, deps).
# Excepción: los módulos de `motor/core` exclusivos del stream no deben reiniciar
# el motor completo (capturar un fallo de una cámara no justifica parar el resto).
STREAM_ONLY_CORE='^motor/core/(stream_capture|stream_health|stream_capture_metrics)\.py$'
CORE_COMPARTIDO="$(printf '%s\n' "$CHANGED" | grep -E '^motor/core/' | grep -vE "$STREAM_ONLY_CORE" || true)"
SYSTEMD_MOTOR="$(printf '%s\n' "$CHANGED" | grep -E '^deploy/systemd/' | grep -vE '^deploy/systemd/(rf-josvision-runtime|rf-labui)\.service$' || true)"
if [ -n "$CORE_COMPARTIDO" ] || [ -n "$SYSTEMD_MOTOR" ] || printf '%s\n' "$CHANGED" | grep -qE '^(libs/db\.php|config/config\.php|deploy/apache/|deploy/install_services\.sh$|motor/requirements\.txt)'; then
    SVC="$SVC $ALL_SERVICES"
fi
if [ "$ALL" = 1 ] || [ "$FORCE_ALL" = 1 ]; then
    SVC=" $ALL_SERVICES"
fi
SVC="$(for s in $SVC; do echo "$s"; done | sort -u | tr '\n' ' ' | sed 's/ *$//')"

# Respetar el apagado deliberado: no arrancar unidades disabled+inactive.
# Un `systemctl restart` arrancaría una unit apagada a mano, incluso disabled.
SVC_FILTERED=""
for s in $SVC; do
    if ! systemctl is-enabled --quiet "$s" 2>/dev/null && ! systemctl is-active --quiet "$s" 2>/dev/null; then
        echo "[deploy] $s disabled+inactive: se mantiene apagado"
        continue
    fi
    SVC_FILTERED="$SVC_FILTERED $s"
done
SVC="$(for s in $SVC_FILTERED; do echo "$s"; done | sort -u | tr '\n' ' ' | sed 's/ *$//')"

# Si el pipeline de stream tiene autoridad, los PRODUCTORES legacy no deben
# arrancar: crearían doble escritura. Se excluyen aunque estén enabled y se
# detienen si quedaran vivos. La ingesta PHP (rf-clasificador) sí se mantiene.
STREAM_AUTHORITY=0
if systemctl is-active --quiet rf-stream 2>/dev/null; then
    MODE_STREAM="$(grep -m1 '^RF_STREAM_MODE=' .env 2>/dev/null | cut -d= -f2- | tr -d ' \t"')"
    [ "${MODE_STREAM:-shadow}" = "authority" ] && STREAM_AUTHORITY=1
fi
if [ "$STREAM_AUTHORITY" = 1 ]; then
    SVC_NEW=""
    for s in $SVC; do
        case "$s" in
            rf-capturador|rf-detector)
                echo "[deploy] stream authority: se omite $s (doble escritura)"
                ;;
            *) SVC_NEW="$SVC_NEW $s" ;;
        esac
    done
    SVC="$SVC_NEW"
    systemctl stop rf-capturador rf-detector 2>/dev/null || true
fi
SVC="$(for s in $SVC; do echo "$s"; done | sort -u | tr '\n' ' ' | sed 's/ *$//')"

if [ -z "$SVC" ]; then
    echo "[deploy] cambios sin impacto en daemons activos (solo web/docs/standby). Pull aplicado."
    PREV_TS="$(rf_marker_get "$ROLE" restart_ts || true)"
    [ -n "$PREV_TS" ] || PREV_TS="$(rf_marker_get "$ROLE" ts || true)"
    rf_marker_set "$ROLE" "$NEW" "" "$PREV_TS"
    # Muestra de monitorización con el SHA nuevo (si no, el smoke la ve vieja).
    systemctl start rf-v45-metrics.service 2>/dev/null || true
    exit 0
fi

echo "[deploy] reiniciando:$SVC"
# V4.7 B06: instante PRE-reinicio para que el smoke exija procesos >= este ts.
RESTART_TS="$(date +%s)"
systemctl restart $SVC
sleep 3
FAILSV=0
for s in $SVC; do
    st=$(systemctl is-active "$s" 2>/dev/null || true)
    printf '  %-22s %s\n' "$s" "$st"
    [ "$st" = "active" ] || FAILSV=1
done
if [ "$FAILSV" = 0 ]; then
    # V4.6 F02/F10: genera ya una muestra de monitorizacion con el SHA nuevo.
    systemctl start rf-v45-metrics.service 2>/dev/null || true
    rf_marker_set "$ROLE" "$NEW" "$SVC" "$RESTART_TS"
    echo "[deploy] OK — produccion actualizada y servicios en verde."
else
    echo "[deploy] ALERTA: algun servicio no esta active (revisar journalctl)."
    exit 4
fi
REMOTE
)"

REMOTE_SCRIPT="${REMOTE_SCRIPT//__PROD_PATH__/$PROD_PATH}"
REMOTE_SCRIPT="${REMOTE_SCRIPT//__ALL__/$ALL}"
REMOTE_SCRIPT="${REMOTE_SCRIPT//__NO_RESTART__/$NO_RESTART}"

if [ "$DRY_RUN" = 1 ]; then
    if [ -z "$PROD_HOST" ]; then
        echo "===== dry-run SIN .env: RF_PROD_HOST no configurado; no se ejecutará nada en remoto ====="
    else
        echo "===== dry-run: comandos que se ejecutarían en ${PROD_USER}@${PROD_HOST} ====="
    fi
    printf '%s\n' "$REMOTE_SCRIPT"
    exit 0
fi

echo "==> Desplegando en ${PROD_USER}@${PROD_HOST} (${PROD_PATH})"
printf '%s' "$REMOTE_SCRIPT" | "${SSH[@]}" "bash -s"
