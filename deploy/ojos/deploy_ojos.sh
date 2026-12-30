#!/usr/bin/env bash
# =============================================================================
# deploy_ojos.sh — aplica `main` en la instancia personal (liveyourdre2).
#
# No usa SSH: el código de `ojos` vive en el mismo checkout que se despliega.
# Hace pull fast-forward, gate de sintaxis, migraciones SQL nuevas, recarga de
# PHP-FPM/Apache (solo si el diff toca web) y reinicio de los servicios del
# motor personal AFECTADOS por el diff. Si el motor está en standby
# (rf-capturador disabled+inactive) NO reactiva las unidades apagadas a mano:
# solo reinicia las que siguen enabled/active (p. ej. rf-live).
#
# Uso (root): bash deploy/ojos/deploy_ojos.sh [--no-pull] [--no-restart] [--dry-run]
#   --dry-run: informa de los cambios y servicios que se reiniciarían; NO hace
#              pull, ni migraciones, ni recargas, ni reinicios (no requiere root).
# =============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$DIR/.env"
SECRETS_DIR="/root/onx-secrets/ojos"
APPLIED="$SECRETS_DIR/applied_sql.txt"
NO_PULL=0; NO_RESTART=0; DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --no-pull) NO_PULL=1 ;;
        --no-restart) NO_RESTART=1 ;;
        --dry-run) DRY_RUN=1 ;;
        *) echo "flag desconocida: $arg" >&2; exit 2 ;;
    esac
done

# Servicios afectados por un diff (misma semántica que deploy_prod.sh).
affected_services() {
    local changed="$1" svc="" core
    _want() { if printf '%s\n' "$changed" | grep -qE "$1" 2>/dev/null; then svc="$svc $2"; fi; }
    _want '^(capturador\.php|motor/guarda_movimientosV3\.py)$' 'rf-capturador'
    _want '^(detector\.php|motor/procesa_video\.py|motor/archiva_video\.py|motor/cruces\.py|motor/clasificador\.py)$' 'rf-detector'
    _want '^(motor/clasificador\.py|motor/clasificador_bridge\.py|motor/clasificador_pool\.py|motor/clasificador_queue\.py)$' 'rf-clasificador-serve'
    _want '^clasificadorV2\.php$' 'rf-clasificador'
    _want '^(conciliador\.php|libs/conciliador\.php)$' 'rf-conciliador'
    _want '^(vinculador\.php|libs/vinculos\.php)$' 'rf-vinculador'
    _want '^(alarmador\.php|libs/alarmas\.php)$' 'rf-alarmador'
    _want '^(procesos_panel_control\.php|motor/pose\.py)$' 'rf-panel-control'
    _want '^live/' 'rf-live'
    _want '^motor/photo_worker\.py$' 'rf-photo'
    _want '^motor/(pipeline_service|pipeline_dispatcher|pipeline_collector|pipeline_reconcile)\.py$' 'rf-pipeline'
    _want '^motor/(stream_runner|stream_inference_worker|stream_camera_worker|stream_service|local_publication_sink|evidence_clip_writer|consolidar_nacidos)\.py$' 'rf-stream'
    _want '^motor/(stream_capture_isolated|stream_capture_metrics)\.py$' 'rf-stream'
    _want '^motor/core/(stream_capture|stream_health)\.py$' 'rf-stream'
    _want '^motor/cruces\.py$' 'rf-stream'
    core="$(printf '%s\n' "$changed" | grep -E '^motor/core/' | grep -vE '^motor/core/(stream_capture|stream_health|stream_capture_metrics)\.py$' || true)"
    # Las units del runtime/labui de JosVision NO pertenecen al motor facial:
    # un cambio en deploy/systemd/rf-josvision-runtime.service no debe reiniciar
    # capturador/detector/clasificador/...
    systemd_core="$(printf '%s\n' "$changed" | grep -E '^deploy/systemd/' | grep -vE '^deploy/systemd/(rf-josvision-runtime|rf-labui)\.service$' || true)"
    if [ -n "$core" ] || [ -n "$systemd_core" ] || printf '%s\n' "$changed" | grep -qE '^(libs/db\.php|config/config\.php|deploy/apache/|deploy/install_services\.sh$|motor/requirements\.txt)'; then
        svc="$svc rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-photo rf-pipeline rf-stream rf-stream-viavalentia"
    fi
    for s in $svc; do echo "$s"; done | sort -u | tr '\n' ' ' | sed 's/ *$//'
}

if [ "$DRY_RUN" = 1 ]; then
    echo "[ojos] dry-run: NO se hace pull, ni migraciones, ni recarga de PHP/Apache, ni reinicios."
    BASE_REF=""
    for ref in refs/remotes/origin/main origin/main main; do
        if git -C "$DIR" rev-parse -q --verify "$ref" >/dev/null 2>&1; then BASE_REF="$ref"; break; fi
    done
    CHANGED_DRY=""
    if [ -n "$BASE_REF" ]; then
        CHANGED_DRY="$(git -C "$DIR" diff --name-only "$BASE_REF" -- 2>/dev/null || true)"
    fi
    echo "[ojos] base de comparación: ${BASE_REF:-ninguna}"
    echo "[ojos] ficheros cambiados: $(printf '%s\n' "$CHANGED_DRY" | grep -c . || true)"
    SVC_DRY="$(affected_services "$CHANGED_DRY")"
    if [ -z "${SVC_DRY// /}" ]; then
        echo "[ojos] servicios afectados: ninguno (no se reiniciaría ningún servicio)"
        if printf '%s\n' "$CHANGED_DRY" | grep -qE '(^admin/|\.php$|^deploy/apache/)'; then
            echo "[ojos] se recargarían PHP-FPM/Apache (cambios web)"
        else
            echo "[ojos] PHP-FPM/Apache: sin recarga (sin cambios web)"
        fi
        if printf '%s\n' "$CHANGED_DRY" | grep -qE '^(deploy/labui/|labs/josvision/|packages/josvision/)'; then
            echo "[ojos] se instalaría/reiniciaría rf-labui (/rf/lab, solo 127.0.0.1:8790)"
        fi
    else
        echo "[ojos] servicios que se reiniciarían:$SVC_DRY"
    fi
    exit 0
fi

[ "$(id -u)" -eq 0 ] || { echo "ERROR: ejecuta como root" >&2; exit 2; }
mkdir -p "$SECRETS_DIR"; chmod 700 "$SECRETS_DIR"

# Directorio runtime de snapshots (Live + trazador), escribible por el web.
mkdir -p "$DIR/admin/fotos_camara"
chown www-data:www-data "$DIR/admin/fotos_camara" 2>/dev/null || true
chmod 775 "$DIR/admin/fotos_camara"

# V4.6 F02/A01: marcador FUERA DE GIT del ultimo despliegue aplicado a ojos.
# El workflow ya actualiza `main` antes de llamar al deploy: sin este marcador
# OLD == NEW y no se reiniciaba nada (ojos seguia con codigo anterior).
ROLE="ojos"

OLD="$(git -C "$DIR" rev-parse HEAD)"
if [ "$NO_PULL" = 0 ]; then
    git -C "$DIR" fetch --quiet origin main
    git -C "$DIR" pull --ff-only origin main
fi
NEW="$(git -C "$DIR" rev-parse HEAD)"
# Se carga DESPUES del pull: el helper puede venir en el propio commit.
. "$DIR/deploy/rf_deploy_marker.sh"
MARKER_SHA="$(rf_marker_get "$ROLE" sha || true)"
MARKER_VALID=0
if [ -n "$MARKER_SHA" ] && git -C "$DIR" cat-file -e "${MARKER_SHA}^{commit}" 2>/dev/null; then
    MARKER_VALID=1
fi
DEPLOY_STALE="$(rf_deploy_stale "$MARKER_SHA" "$NEW")"
CHANGED=""
if [ "$OLD" != "$NEW" ]; then
    CHANGED="$(git -C "$DIR" diff --name-only "$OLD" "$NEW")"
fi
# V4.12: diff desde el último despliegue confirmado si el marcador es válido.
if [ "$DEPLOY_STALE" = "1" ] && [ "$MARKER_VALID" = "1" ]; then
    CHANGED="$(git -C "$DIR" diff --name-only "$MARKER_SHA" "$NEW" 2>/dev/null || true)"
fi
CHANGED_NONEMPTY=0; [ -n "$CHANGED" ] && CHANGED_NONEMPTY=1
FORCE_ALL="$(rf_deploy_force_all_needed "$MARKER_SHA" "$NEW" "$CHANGED_NONEMPTY" "$MARKER_VALID")"
# V4.12: con diff FIABLE se reinicia SOLO lo afectado (un cambio solo de
# panel ya no reinicia el motor: ver deploy_prod.sh).
if [ "$DEPLOY_STALE" = "1" ] && { [ "$CHANGED_NONEMPTY" = "0" ] || [ "$MARKER_VALID" != "1" ]; }; then
    FORCE_ALL=1
fi
if [ "$OLD" = "$NEW" ]; then
    echo "[ojos] sin cambios de código ($NEW)."
else
    echo "[ojos] $OLD -> $NEW"
fi
if [ "$DEPLOY_STALE" = 1 ]; then
    echo "[ojos] marcador=${MARKER_SHA:0:7} != main=${NEW:0:7} -> despliegue real forzado (force_all=$FORCE_ALL)"
fi

# Gate de sintaxis de lo cambiado.
FAIL=0
while IFS= read -r f; do
    [ -n "$f" ] || continue
    [ -f "$DIR/$f" ] || continue
    case "$f" in
        *.php) php -l "$DIR/$f" >/dev/null 2>&1 || { echo "[ojos] SYNTAX ERROR PHP: $f"; FAIL=1; } ;;
        *.py)  "$DIR/motor/venv/bin/python" -m py_compile "$DIR/$f" >/dev/null 2>&1 || { echo "[ojos] SYNTAX ERROR PY: $f"; FAIL=1; } ;;
    esac
done <<< "$CHANGED"
if [ "$FAIL" = 1 ]; then
    echo "[ojos] ABORTADO por errores de sintaxis" >&2
    exit 3
fi


units_missing() {
    # V4.5: alguna unit gestionada por el instalador no está copiada a
    # /etc/systemd/system (p. ej. el commit lo integró el workflow y este
    # checkout ya no ve diff, pero la unit nueva falta). Idempotente.
    local tok ext f
    for tok in $(sed -n 's/^[A-Z_]*=(\(.*\))/\1/p' "$DIR/deploy/install_services.sh" | grep -oE 'rf-[a-z0-9-]+'); do
        for ext in service timer; do
            [ -f "$DIR/deploy/systemd/$tok.$ext" ] || continue
            f="/etc/systemd/system/$tok.$ext"
            [ -f "$f" ] || { echo "$tok.$ext"; return 0; }
        done
    done
}

# Units systemd: instalarlas si cambiaron o si falta alguna unit gestionada
# (sin arrancarlas; el arranque es controlado con deploy/start_pipeline.sh).
if printf '%s\n' "$CHANGED" | grep -qE '^(deploy/systemd/|deploy/install_services\.sh$)' \
        || [ -n "$(units_missing)" ]; then
    echo "[ojos] units/instalador cambiados o unit ausente -> instalando systemd"
    bash "$DIR/deploy/install_services.sh" >/dev/null
fi

# UI de laboratorio JosVision (/rf/lab -> 127.0.0.1:8790): unit propia,
# aislada del motor. Se instala/reinicia si cambia el laboratorio o si la unit
# aún no existe; no entra en la lista de servicios del motor.
# Solo se reinstala/reinicia rf-labui si cambia CODIGO que el proceso sirve o su
# unidad; cambios en tests/herramientas/docs del laboratorio (labs/josvision/tests,
# tools, verify_*) no justifican reiniciar el servicio (T-COR08-08).
if printf '%s\n' "$CHANGED" | grep -qE '^(deploy/labui/|labs/josvision/src/|packages/josvision/src/|packages/josvision-runtime/src/)' \
        || [ ! -f /etc/systemd/system/rf-labui.service ]; then
    echo "[ojos] laboratorio JosVision -> instalando/reiniciando rf-labui"
    bash "$DIR/deploy/labui/install.sh"
fi

# RT-12: no basta con que la unit este "active" ni con que Git este al dia.
# Se compara el codigo que el proceso dice haber CARGADO al arrancar con el
# checkout actual; si sirve una revision anterior, el despliegue falla.
if systemctl is-active --quiet rf-labui.service 2>/dev/null; then
    # V4.12: con la máquina cargada labui puede tardar >5 s en contestar;
    # antes un simple tiempo de espera hacía fallar el despliegue entero.
    if ! python3 "$DIR/labs/josvision/tools/verify_loaded_revision.py" \
            --url "http://127.0.0.1:8790/rf/lab/api/status" \
            --timeout 20 \
            --repo-root "$DIR" > /tmp/rf-labui-revision.json 2>&1; then
        echo "[ojos] ERROR: rf-labui sirve codigo de una revision anterior al checkout" >&2
        cat /tmp/rf-labui-revision.json >&2 || true
        echo "[ojos] pista: bash $DIR/deploy/labui/install.sh  (reinicia la unit y vuelve a desplegar)" >&2
        exit 5
    fi
    echo "[ojos] rf-labui: revision cargada verificada ($(cat /tmp/rf-labui-revision.json | head -c 200))"
fi

# Servicio autonomo del runtime JosVision (rf-josvision-runtime, gestor de
# sesiones). Se instala/actualiza cuando cambia el runtime o su unidad, o si
# la unidad no esta instalada/activa. No toca el motor facial.
if printf '%s\n' "$CHANGED" | grep -qE '^(deploy/runtime/|deploy/systemd/rf-josvision-runtime\.service$|packages/josvision-runtime/|labs/josvision/src/josvision_lab/labui-assets/|deploy/labui/)' \
        || [ ! -f /etc/systemd/system/rf-josvision-runtime.service ] \
        || ! systemctl is-active --quiet rf-josvision-runtime.service 2>/dev/null; then
    echo "[ojos] runtime JosVision -> instalando/reiniciando rf-josvision-runtime"
    bash "$DIR/deploy/runtime/install.sh" --enable
fi
if systemctl is-active --quiet rf-josvision-runtime.service 2>/dev/null; then
    # V4.12: margen bajo carga (3 s fallaba con la máquina a carga 30).
    if ! curl -fsS --max-time 15 http://127.0.0.1:8795/readyz >/tmp/rf-josvision-readyz.json 2>&1; then
        echo "[ojos] ERROR: rf-josvision-runtime activo pero NO listo (modelo/proveedor)" >&2
        cat /tmp/rf-josvision-readyz.json >&2 || true
        exit 6
    fi
    echo "[ojos] rf-josvision-runtime listo: $(head -c 200 /tmp/rf-josvision-readyz.json)"
else
    echo "[ojos] AVISO: rf-josvision-runtime no activo" >&2
fi

# Correcciones manuales de identidad: wrapper + regla sudoers para www-data
# (el panel corre como www-data y los datos de identidad son de root).
if printf '%s\n' "$CHANGED" | grep -qE '^deploy/(sudoers/rf-identidad$|rf_identidad\.sh$|install_identity_ctl\.sh$)' \
        || [ ! -f /etc/sudoers.d/rf-identidad ]; then
    echo "[ojos] correcciones manuales de identidad -> instalando wrapper (sudoers)"
    bash "$DIR/deploy/install_identity_ctl.sh" || echo "[ojos] AVISO: no se pudo instalar rf-identidad" >&2
fi

# Migraciones SQL nuevas (las históricas ya están en applied_sql.txt).
set -a; . "$ENV_FILE"; set +a
DB_NAME="${RF_DB_NAME:?}"
touch "$APPLIED"
if [ -d "$DIR/sql" ]; then
    while IFS= read -r f; do
        base="$(basename "$f")"
        grep -qxF "$base" "$APPLIED" && continue
        echo "[ojos] aplicando migración $base"
        MYSQL_PWD="${RF_DB_PASS:-}" mysql -u"${RF_DB_USER:-root}" -h"${RF_DB_HOST:-localhost}" "$DB_NAME" < "$f" \
            || { echo "[ojos] SQL ERROR: $base" >&2; exit 4; }
        echo "$base" >> "$APPLIED"
    done < <(find "$DIR/sql" -maxdepth 1 -name '*.sql' | sort)
fi

# Proxy WebSocket /rf/lab/ws: sin upgrade=websocket Apache responde 426 y el
# navegador cierra JVR1 con 1006. Se aplica de forma idempotente siempre que
# falte la regla (o cambie el parcheador), aunque el diff de git no la incluya.
NEED_APACHE_RELOAD=0
if printf '%s\n' "$CHANGED" | grep -qE '^deploy/ojos/patch_apache\.py$' \
        || ! grep -q 'ProxyPass /rf/lab/ws .*upgrade=websocket' /etc/apache2/sites-available/panels-internal.conf 2>/dev/null \
        || ! grep -q 'ProxyPass /rf/lab/ws .*upgrade=websocket' /etc/apache2/sites-available/josue.ink-le-ssl.conf 2>/dev/null; then
    python3 "$DIR/deploy/ojos/patch_apache.py"
    NEED_APACHE_RELOAD=1
fi

# Recargar PHP-FPM/Apache SOLO si el diff toca web (admin/, *.php o vhost) o
# si acaba de corregirse el proxy WebSocket del laboratorio.
if printf '%s\n' "$CHANGED" | grep -qE '(^admin/|\.php$|^deploy/apache/)' \
        || [ "$NEED_APACHE_RELOAD" = 1 ]; then
    SOCK="$(ls -1 /run/php/php[0-9]*-fpm.sock 2>/dev/null | sort -V | tail -1 || true)"
    if [ -n "$SOCK" ]; then
        PHPVER="$(basename "$SOCK" | sed -E 's/^php([0-9.]+)-fpm\.sock$/\1/')"
        systemctl reload "php$PHPVER-fpm" 2>/dev/null || true
    fi
    apache2ctl configtest >/dev/null 2>&1 && systemctl reload apache2 2>/dev/null || true
else
    echo "[ojos] PHP-FPM/Apache: sin recarga (sin cambios web)"
fi

if [ "$NO_RESTART" = 1 ]; then
    echo "[ojos] --no-restart: código aplicado."
    exit 0
fi

SVC="$(affected_services "$CHANGED")"
if [ "$FORCE_ALL" = 1 ]; then
    # V4.6 F02/A01: sin diff fiable (workflow ya integro main) se reinician
    # todos los servicios gestionados; los disabled+inactive se filtran abajo
    # (nunca se reactiva el standby deliberado).
    SVC="rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-photo rf-pipeline rf-stream rf-stream-viavalentia"
fi
if [ -z "${SVC// /}" ]; then
    echo "[ojos] cambios sin impacto en daemons activos (solo web/docs/labs). Pull aplicado."
    # Nada se ha reiniciado: conserva el ts del último reinicio real. Si se
    # pusiera `now`, el smoke exigiría procesos arrancados después del marcador
    # y fallaría aunque los servicios siguieran sirviendo el código correcto.
    PREV_TS="$(rf_marker_get "$ROLE" restart_ts || true)"
    [ -n "$PREV_TS" ] || PREV_TS="$(rf_marker_get "$ROLE" ts || true)"
    rf_marker_set "$ROLE" "$NEW" "" "$PREV_TS"
    # Muestra de monitorización con el SHA nuevo (si no, el smoke la ve vieja).
    systemctl start rf-v45-metrics.service 2>/dev/null || true
    exit 0
fi

# Motor deliberadamente en standby (capturador disabled + inactive): el
# despliegue no reactiva lo apagado a mano. En ojos el standby replica el
# estado de laboral: motor apagado y rf-live activo.
if ! systemctl is-enabled --quiet rf-capturador 2>/dev/null && ! systemctl is-active --quiet rf-capturador 2>/dev/null; then
    echo "[ojos] rf-capturador disabled+inactive -> motor en standby"
fi
# Respetar SIEMPRE las unidades disabled+inactive (mismo criterio que
# deploy_prod.sh): un `systemctl restart` las arrancaría. En ojos rf-stream
# puede quedar así mientras ojos no haya migrado a rf-stream authority
# (el runner ya admite RTSP y HTTP/MJPEG; ver docs/specs/53).
ACTIVOS=""
for s in $SVC; do
    if systemctl is-enabled --quiet "$s" 2>/dev/null || systemctl is-active --quiet "$s" 2>/dev/null; then
        ACTIVOS="$ACTIVOS $s"
    else
        echo "[ojos] $s disabled+inactive: se mantiene apagado"
    fi
done
SERVICES="$ACTIVOS"

# Si rf-stream está habilitado/activo en authority (camino al que migramos ojos),
# los productores legacy (capturador/detector) no deben arrancar: crearían doble
# escritura de clips/vídeos. Se excluyen y se detienen si quedaran vivos.
STREAM_AUTHORITY=0
if systemctl is-enabled --quiet rf-stream 2>/dev/null || systemctl is-active --quiet rf-stream 2>/dev/null; then
    MODE_STREAM="$(grep -m1 '^RF_STREAM_MODE=' "$DIR/.env" 2>/dev/null | cut -d= -f2- | tr -d ' \t"')"
    [ "${MODE_STREAM:-shadow}" = "authority" ] && STREAM_AUTHORITY=1
fi
if [ "$STREAM_AUTHORITY" = 1 ]; then
    SVC_FILTERED=""
    for s in $SERVICES; do
        case "$s" in
            rf-capturador|rf-detector)
                echo "[ojos] stream authority: se omite $s (doble escritura)"
                ;;
            *) SVC_FILTERED="$SVC_FILTERED $s" ;;
        esac
    done
    SERVICES="$SVC_FILTERED"
    systemctl stop rf-capturador rf-detector 2>/dev/null || true
fi

if [ -z "${SERVICES// /}" ]; then
    echo "[ojos] standby: no hay servicios activos que reiniciar."
    PREV_TS="$(rf_marker_get "$ROLE" restart_ts || true)"
    [ -n "$PREV_TS" ] || PREV_TS="$(rf_marker_get "$ROLE" ts || true)"
    rf_marker_set "$ROLE" "$NEW" "" "$PREV_TS"
    systemctl start rf-v45-metrics.service 2>/dev/null || true
    exit 0
fi

echo "[ojos] reiniciando servicios personales:$SERVICES"
# V4.7 B06: instante PRE-reinicio para que el smoke exija procesos >= este ts.
RESTART_TS="$(date +%s)"
systemctl restart $SERVICES
sleep 4
FAILSV=0
for s in $SERVICES; do
    st="$(systemctl is-active "$s" 2>/dev/null || true)"
    printf '  %-24s %s\n' "$s" "$st"
    [ "$st" = "active" ] || FAILSV=1
done
if [ "$FAILSV" = 1 ]; then
    echo "[ojos] AVISO: algún servicio no está active; revisa journalctl" >&2
    exit 5
fi
# V4.6 F02/F10: genera ya una muestra de monitorizacion con el SHA nuevo.
systemctl start rf-v45-metrics.service 2>/dev/null || true
rf_marker_set "$ROLE" "$NEW" "$SERVICES" "$RESTART_TS"
echo "[ojos] deploy OK"
