#!/usr/bin/env bash
# =============================================================================
# reset_datos.sh — Reinicio del sistema de reconocimiento facial.
#
# Vuelve a cero los datos de identidad y movimiento para que el sistema
# empiece a capturar y aprender caras NUEVAS desde cero, conservando toda la
# configuración (cámaras, líneas, plano, local, usuarios, auto-login).
#
# Qué BORRA:
#   BD (tablas de datos):    personas, estancias, fotos, videos, cruces_lineas,
#                            fichajes, alarmas, foto_audits, foto_audit_events,
#                            personas_avatar, avistamientos,
#                            asignaciones_historial, restricciones_identidad
#   Galería (motor):         motor/bbdd_reconocimiento/*/face_enc_v2
#   Media / colas (motor):   caras/, videos/, videos_archivo/, feedback/,
#                            revision/, removidas/, inicial/, alinear_caras/,
#                            fotos_lineas/, videos_lineas/, photo_queue/,
#                            dedup/, audit_queue/, llm_cache/
#   Estado runtime (motor):  logs/, backups/ (incl. .bak de face_enc_v2),
#                            revision_cuerpos/, calibrador/deriva/ y la cola de
#                            marcadores aux/ (markers, .intentos, procesar_*.txt)
#   Pipeline tiempo real:    motor/jobs/ (cola duradera y generaciones),
#                            motor/artifacts/ (manifiestos) y las peticiones/
#                            retornos pendientes de esta instancia en SuperServer.
#   Fotos publicadas (panel): admin/caras_procesadas/ (jpg + avatares/) y los
#                            uploads de registro (admin/files/videos_registro*)
#
# Qué CONSERVA:
#   BD (config):             camaras, locales, lineas, lineas_plano, nodos,
#                            senderos, senderos_puntos, dispositivos_autologin,
#                            alarmas_telefonos
#   BD (calibración):        calibraciones (journal de parámetros de análisis
#                            por cámara; NO es identidad)
#   Runtime (motor):         models/, venv/
#
# USO:  sudo bash deploy/reset_datos.sh [--hold N] [--dry-run] [--no-start]
#                                     [--expect-host NOMBRE] [--no-autoenroll-guard]
#   El script: (A) detiene los servicios, (A2) MATA TODOS los procesos RF
#   (incluidos huérfanos/hijos/ffmpeg que systemd no cubre) y VERIFICA que no
#   queda ninguno vivo, (B) vacía la BD, (C) borra galería/media/estado runtime
#   y (D) REARCA los servicios y rearma los timers. Robusto por SSH: mata por
#   PID sin matarse a sí mismo.
#   --hold N : tras parar, espera N segundos y re-verifica que todo sigue caído
#              antes de rearrancar (evidencia visible de parada total).
#   --dry-run: lista lo que se va a borrar sin tocar nada.
#   --no-start (alias --keep-off): hace el purge completo (fases A/A2/B/C) pero
#              NO rearranca servicios ni timers al final: el motor queda APAGADO.
#              La guarda de RF_AUTOENROLL_NEW sí se aplica (el .env queda listo
#              para cuando el operador reencienda con deploy/rf_power.sh on).
#   --no-autoenroll-guard: NO fuerza RF_AUTOENROLL_NEW (preserva la configuración
#              tal cual; lo usa reset_all.sh para dejar el .env intacto).
#   --expect-host NOMBRE: aborta si `hostname` no coincide (protección de instancia).
#
# GUARDA ANTI-TRAMPA (2026-09-29): tras vaciar la galería, un clasificador con
#   RF_AUTOENROLL_NEW inactivo no puede producir ningún `match` y no crearía
#   identidades nunca (todo a revisión; panel de Visitantes vacío). La FASE D
#   asegura RF_AUTOENROLL_NEW=1 en `.env` (con copia .bak) antes de rearrancar.
#   Además el motor fuerza el alta cuando la galería está vacía (bootstrap en
#   `debe_crear_identidad`), por si el flag se desactivara de nuevo.
# =============================================================================
set -euo pipefail

DRY_RUN=0
HOLD=0
NO_START=0
NO_AUTOENROLL_GUARD=0
EXPECT_HOST=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --hold) HOLD="${2:-0}"; shift ;;
    --hold=*) HOLD="${1#--hold=}" ;;
    --no-start|--keep-off) NO_START=1 ;;
    --no-autoenroll-guard) NO_AUTOENROLL_GUARD=1 ;;
    --expect-host) EXPECT_HOST="${2:-}"; shift ;;
    --expect-host=*) EXPECT_HOST="${1#--expect-host=}" ;;
    -h|--help) sed -n '2,45p' "$0"; exit 0 ;;
    *) printf '[reset] ERROR: flag desconocida: %s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done
[[ "${HOLD}" =~ ^[0-9]+$ ]] || { printf '[reset] ERROR: --hold requiere un entero\n' >&2; exit 2; }

# --- Localización del proyecto -----------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROYECTO="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOCAL_ID=1   # local activo (directorios bajo motor/.../<local_id>)

# Credenciales BD desde .env del proyecto (misma fuente que libs/db.php)
ENV_FILE="${PROYECTO}/.env"
BD_NAME="reconocimientofacial"
BD_USER=""
BD_PASS=""
if [[ -f "${ENV_FILE}" ]]; then
  while IFS='=' read -r k v; do
    k="${k// /}"; v="${v// /}"
    case "${k}" in
      RF_DB_NAME) BD_NAME="${v}" ;;
      RF_DB_USER) BD_USER="${v}" ;;
      RF_DB_PASS) BD_PASS="${v}" ;;
    esac
  done < <(grep -E '^RF_DB_' "${ENV_FILE}" || true)
fi

# Identidad de instancia OBLIGATORIA. Nunca se asume la laboral: un reset en la
# instancia equivocada borraría la cola/retornos de otro proyecto.
PROJECT_ID="${RF_SUPERSERVER_PROJECT:-}"
if [[ -z "${PROJECT_ID}" && -f "${ENV_FILE}" ]]; then
  PROJECT_ID="$(grep -m1 '^RF_SUPERSERVER_PROJECT=' "${ENV_FILE}" 2>/dev/null \
                | cut -d= -f2- | tr -d ' \t"' || true)"
fi
[[ -n "${PROJECT_ID}" ]] || { printf '[reset] ERROR: RF_SUPERSERVER_PROJECT vacío en %s; abortado sin tocar datos\n' "${ENV_FILE}" >&2; exit 2; }
MODE_DIR="${RF_MODE_DIR:-/var/lib/taildeck/projects}"
MODE_FILE="${MODE_DIR}/${PROJECT_ID}.mode"
PREV_FILE="${MODE_FILE}.rf-prev"

# Servicios que escriben datos (se detienen durante el reset).
# rf-live NO va aquí: el "En Directo" debe seguir visible durante y después del
# reset. rf-reprocesa es un oneshot de larga duración: se para aparte.
SERVICIOS=(rf-capturador rf-detector rf-clasificador rf-clasificador-serve \
           rf-conciliador rf-vinculador rf-alarmador rf-photo \
           rf-panel-control rf-pipeline rf-stream)
STOP_EXTRA=(rf-reprocesa)
LIVE_SERVICE=rf-live

# Tablas de DATOS (se vacían) vs CONFIG (se conservan)
# F4 (2026-12-08): avistamientos y su historial/restricciones son identidad y
# actividad, no configuración. Si no se truncan, un reset deja pases y
# asignaciones de la campaña anterior (y puede fallar por claves foráneas).
TABLAS_DATOS=(asignaciones_historial avistamientos restricciones_identidad \
              personas estancias fotos videos cruces_lineas fichajes \
              alarmas foto_audits foto_audit_events personas_avatar)

# Directorios de datos del motor que se borran
RUTAS_BORRAR=(
  "motor/bbdd_reconocimiento/${LOCAL_ID}/face_enc_v2"
  "motor/bbdd_reconocimiento/${LOCAL_ID}/face_enc_v2.lock"
  # Pipeline en tiempo real (Fase 9): cola duradera, manifiestos de artefactos y
  # métricas/publicaciones. Los segmentos `.units/` viven bajo motor/videos y se
  # borran con el resto de vídeos.
  "motor/jobs"
  "motor/artifacts"
  # Pipeline de stream (2026-12-02): clips de evidencia, spool durable y el
  # índice de revisión deduplicado. Son datos derivados de identidad y deben
  # vaciarse en un reset a cero; si no, arrastran caras y tarjetas previas.
  "motor/stream_clips"
  "motor/stream_spool"
  "motor/revision_index"
  # Ledger de publicaciones del stream (2026-12-04): sobrevivía al reset y
  # arrastraba decisiones y keys de la captura anterior, ensuciando las
  # auditorías foto↔decisión. Es estado runtime, no configuración.
  "motor/stream_published"
  # `motor/caras` entero (no solo el local): contiene lotes de crops y metadatos
  # de caras en directorios OCULTOS (.batch_<local>_<cam>_<hash>/, .faces_*.json)
  # que un borrado por-local dejaba atrás. Se recrea `motor/caras/1` después.
  "motor/caras"
  "motor/videos/${LOCAL_ID}"
  "motor/videos_archivo/${LOCAL_ID}"
  "motor/feedback/${LOCAL_ID}"
  "motor/revision/${LOCAL_ID}"
  "motor/removidas"
  "motor/inicial"
  "motor/alinear_caras"
  "motor/fotos_lineas"
  "motor/videos_lineas"
  "motor/photo_queue"
  # Dedup persistente y cola de auditoría del clasificador (P1/A1, 2026-09-02):
  # datos runtime de identidad del último merge; sin borrarlos el reset NO sería
  # limpio (el dedup suprime caras ya vistas y audit_queue re-ingesta sidecars).
  "motor/dedup"
  "motor/audit_queue"
  # Registro de retratos por identidad (Fase 2, 2026-09-02): fotos de referencia
  # para VLM/OpenAI/silueta; debe vaciarse con el reset para empezar de cero.
  "motor/portraits/${LOCAL_ID}"
  # Cola de consolidación al nacer (Fase 5/M6, 2026-09-02).
  "motor/pending/${LOCAL_ID}"
  # Fotos publicadas y avatares del panel (2026-09-25): al truncar `fotos` y
  # `personas` los AUTO_INCREMENT se reinician y los IDs se reutilizan; sin
  # borrar los ficheros viejos se asignarían a identidades nuevas.
  "admin/caras_procesadas"
  # Fotos originales y de cámara del panel (identidad de visitantes, gitignored):
  # no estaban cubiertas y también deben vaciarse en un reset a cero.
  "admin/fotos_originales"
  "admin/fotos_camara"
  # Cache de clasificación VLM/OpenAI por hash de imagen (identidad derivada).
  "motor/llm_cache"
  # Salidas/derivados de identidad y de evaluación.
  "motor/reagrupar_out"
  "motor/eval/data"
  "motor/cosas_en_la_cara"
  "motor/laterales_test"
  # Uploads de registro de personas (enrolamiento).
  "admin/files/videos_registro"
  "admin/files/videos_registro_videos"
  "admin/files/videos_registro_videos_partidos"
  "admin/files/videos_registro_posiciones"
  "admin/files/videos_registro_pruebas"
  "admin/files/videos_registro_resultados"
  # Estado runtime de identidad que antes SOBREVIVÍA al reset (lección 2026-09-28):
  # logs del pipeline, backups de face_enc_v2 (identidad antigua), estado de deriva
  # del calibrador y la bandeja de revisión de cuerpos. Se conservan solo models/ y
  # venv/.
  "motor/logs"
  "motor/backups"
  "motor/revision_cuerpos"
  "motor/calibrador/deriva"
  # Cola de evidencia/crops del clasificador, marcadores de reprocesado y
  # diagnóstico de caras: datos runtime de identidad que no estaban cubiertos
  # (untracked / gitignored) y que un reset a cero debe vaciar.
  "motor/photo_evidence"
  "motor/clasificador_daemon"
  "motor/reprocesado"
  "motor/diagnostics"
  # Ledger de evidencia de identidad por pase (F3, 2026-12). Guarda bbox,
  # embeddings y pases vistos: es identidad derivada y debe borrarse.
  "motor/identity_evidence"
  # Spec 41: evidencia de detecciones descartadas por caer en un objeto
  # confirmado (foto enmarcada) y sidecars de avistamiento ya ingeridos. Son
  # datos de la captura anterior; si sobreviven, mezclan campañas en las
  # auditorías. El REGISTRO de objetos (`motor/object_registry`) SÍ se conserva:
  # es configuración de escena, no identidad.
  "motor/object_evidence"
  "motor/avist_sidecar"
  # Evidencia de la campaña de recall (spec 38): anillo, spool, manifiestos,
  # snapshot de BD y cachés del oráculo. Si sobrevive al reset, la correlación
  # mezclaría pases de la captura anterior con la nueva.
  "motor/campania"
  # Cachés y sandboxes del stream/clasificador (identidad de la captura previa).
  "motor/quality_probe"
  "motor/sandbox_stream"
  "motor/clasificador"
  "motor/pool_bridge"
  "motor/procesa_video"
  "motor/reprocesar"
  "motor/archiva_video"
  # Ficheros auxiliares por hilo del runtime (gitignored); se recrea vacío.
  "libs/threads_files_aux"
  # Cola de marcadores del detector (markers .mp4.txt/.avi.txt, contadores
  # .intentos, logs procesar_*.txt y archiva_*). Borrarla entera garantiza que el
  # pipeline no arrastre historial de intentos ni parezca retomar vídeos previos.
  "aux"
)

# =============================================================================
log()  { printf '[reset] %s\n' "$*"; }
die()  { printf '[reset] ERROR: %s\n' "$*" >&2; exit 1; }

cmd() { # cmd <desc> <comando...>
  local desc="$1"; shift
  log "${desc}"
  [[ ${DRY_RUN} -eq 1 ]] && { log "  (dry-run) ${*}"; return 0; }
  "$@"
}

[[ ${DRY_RUN} -eq 1 ]] && log "MODO DRY-RUN: no se ejecutará nada, solo se muestra el plan."

[[ -z "${BD_USER}" ]] && BD_USER="${RF_DB_USER:-}"   # fallback a entorno
[[ -z "${BD_PASS}" ]] && BD_PASS="${RF_DB_PASS:-}"
[[ -z "${BD_USER}" ]] && die "No se pudo leer RF_DB_USER de ${ENV_FILE} ni del entorno"
[[ ${EUID} -eq 0 ]] || [[ ${DRY_RUN} -eq 1 ]] || die "Ejecutar como root: sudo bash ${0}"

# Guarda de host: nunca tocar datos de una instancia equivocada.
if [[ -n "${EXPECT_HOST}" ]]; then
  ACTUAL_HOST="$(hostname)"
  if [[ "${ACTUAL_HOST}" != "${EXPECT_HOST}" ]]; then
    die "host inesperado: ${ACTUAL_HOST} (esperado ${EXPECT_HOST}); abortado sin tocar datos"
  fi
  log "host verificado: ${ACTUAL_HOST}"
fi

# Cliente MySQL (se define antes del fingerprint de configuración).
MYSQL=(mysql -u"${BD_USER}")
[[ -n "${BD_PASS}" ]] && MYSQL+=( -p"${BD_PASS}" )

# --- Huella de configuración (debe sobrevivir al reset) ----------------------
TABLAS_CONFIG=(camaras locales lineas lineas_plano nodos senderos senderos_puntos
               dispositivos_autologin alarmas_telefonos calibraciones)

config_fingerprint() {
  local out="" t c ck
  for t in "${TABLAS_CONFIG[@]}"; do
    c="$("${MYSQL[@]}" -N -e "SELECT COUNT(*) FROM \`${BD_NAME}\`.\`${t}\`" 2>/dev/null || echo "NA")"
    out+="${t}=${c};"
  done
  ck="$("${MYSQL[@]}" -N -e "CHECKSUM TABLE \`${BD_NAME}\`.camaras" 2>/dev/null \
        | awk '{print $2}' || echo "NA")"
  out+="camaras_checksum=${ck:-NA}"
  printf '%s' "${out}"
}

CONFIG_FP_BEFORE="$(config_fingerprint)"
log "huella de configuración previa: ${CONFIG_FP_BEFORE}"

# =============================================================================
# FASE A — detener servicios
# =============================================================================
# Modo local ANTES de parar: evita que un bridge tardío deje peticiones nuevas.
if [[ -d "${MODE_DIR}" ]]; then
  CUR_MODE="$(cat "${MODE_FILE}" 2>/dev/null | tr -d ' \t\r\n' || true)"
  if [[ -n "${CUR_MODE}" && "${CUR_MODE}" != "local" ]]; then
    cmd "Guardar modo previo (${CUR_MODE})" sh -c "printf '%s\\n' '${CUR_MODE}' > '${PREV_FILE}'"
  fi
  cmd "Poner ${PROJECT_ID} en modo local" sh -c "printf '%s\\n' local > '${MODE_FILE}'"
else
  log "  AVISO: no existe ${MODE_DIR}; no se cambia el modo"
fi

log "FASE A: deteniendo servicios que escriben datos..."
for svc in "${SERVICIOS[@]}" "${STOP_EXTRA[@]}"; do
  if systemctl is-active --quiet "${svc}" 2>/dev/null; then
    cmd "Detener ${svc}" systemctl stop "${svc}"
  else
    log "  ${svc}: ya estaba detenido"
  fi
done

# Patrones de procesos RF (se matan con -9; hijos/daemons que systemd no captura).
# Se matan SIEMPRE por PID recogido con pgrep, excluyendo el árbol de este script
# (su propio shell y la sesión SSH que lo invoca), para que FASE A2 jamás se
# suicide ni corte el reset a mitad (lección 2026-09-02: pkill -f con la ruta del
# proyecto mataba el wrapper ssh y el script moría en FASE A2 sin llegar a B/C/D).
PATRONES_KILL=(
  "clasificador.py"
  "clasificador_bridge.py"
  "pipeline_service.py"
  "pool_bridge.py"
  "archiva_video_bridge.py"
  "reprocesar_bridge.py"
  "photo_worker_pool.py"
  "video_orchestrator.py"
  "procesa_video.py"
  "procesa_video_pool.py"
  "archiva_video.py"
  "guarda_movimientosV3.py"
  "pose.py"
  "photo_worker.py"
  "cruces.py"
  "reprocesar.py"
  "enrolamiento.py"
  "juntar_personas"
  "separar_personas.py"
  "detectar_mezclados.py"
  "calibrador.py"
  "vigilar_deriva.py"
  "capturador.php"
  "detector.php"
  "clasificadorV2.php"
  "conciliador.php"
  "vinculador.php"
  "alarmador.php"
  "procesos_panel_control.php"
  "mjpeg-stream.js"
)

# PIDs de la sesión actual (este script + su shell + ancestros SSH): NUNCA matar.
_arbol_no_tocar() {
  local p=$$ out=""
  while [[ "$p" =~ ^[0-9]+$ ]] && [[ "$p" -gt 1 ]]; do
    out="$out $p"
    p=$(awk '{print $4}' "/proc/${p}/stat" 2>/dev/null) || break
  done
  printf '%s' "$out"
}

# PIDs de ffmpeg cuyo cwd es el proyecto (los lanzadores usan rutas RELATIVAS
# `motor/videos/...`, así que pgrep -f no los vería). Evita matar ffmpeg ajenos.
pids_ffmpeg_proyecto() {
  local pid cwd
  for pid in $(pgrep -x ffmpeg 2>/dev/null || true); do
    cwd=$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)
    case "${cwd}" in
      "${PROYECTO}"|"${PROYECTO}"/*) printf '%s\n' "${pid}" ;;
    esac
  done
}

matar_procesos() { # mata por PID los procesos RF vivos, esperando a que terminen
  local no_tocar no_tocar_regex pat base pids pid seen="" targets=()
  no_tocar="$(_arbol_no_tocar)"
  # regex "^(p1|p2|...)$" para filtrar esos PIDs del conteo final
  no_tocar_regex=$(printf '%s\n' "$no_tocar" | tr ' ' '\n' | sed '/^$/d' | paste -sd'|' -)

  # 1) Recoger candidatos por patrón + rutas del proyecto
  pids=""
  for pat in "${PATRONES_KILL[@]}"; do
    pids="$pids $(pgrep -f -- "${pat}" 2>/dev/null || true)"
  done
  pids="$pids $(pgrep -f -- "${PROYECTO}/motor" 2>/dev/null || true)"
  pids="$pids $(pids_ffmpeg_proyecto)"
  for base in capturador.php detector.php clasificadorV2.php conciliador.php \
              vinculador.php alarmador.php procesos_panel_control.php; do
    pids="$pids $(pgrep -f -- "${PROYECTO}/${base}" 2>/dev/null || true)"
  done

  # 2) PIDs únicos excluyendo la sesión actual (nunca matarse a sí mismo)
  for pid in $pids; do
    case " $no_tocar " in
      *" ${pid} "*) continue ;;        # sesión/ssh actual: se ignora
    esac
    case " $seen " in
      *" ${pid} "*) ;;                 # duplicado
      *) seen="$seen $pid"; targets+=("$pid") ;;
    esac
  done

  if [[ ${#targets[@]} -eq 0 ]]; then
    log "  ningún proceso RF vivo que matar"
    return 0
  fi

  log "  matando PIDs: ${targets[*]}"
  kill -9 "${targets[@]}" 2>/dev/null || true

  # 3) Esperar hasta 20 s a que no queden procesos RF (fuera de la sesión actual)
  local i=0 restantes=999
  while (( i < 20 )); do
    restantes=$( { for pat in "${PATRONES_KILL[@]}"; do pgrep -f -- "$pat"; done
                   pgrep -f -- "${PROYECTO}/motor"
                   pids_ffmpeg_proyecto; } 2>/dev/null \
                 | grep -vE "^(${no_tocar_regex})$" | wc -l ) || restantes=0
    (( restantes == 0 )) && break
    sleep 1; i=$((i+1))
  done
  log "  procesos RF restantes tras matar: ${restantes}"
}

# Verificación visible: lista servicios parados y procesos RF vivos (excluye la
# sesión SSH actual). Devuelve 0 si no queda ninguno.
vivos_rf() {
  local no_tocar_regex pat
  no_tocar_regex=$(printf '%s\n' "$(_arbol_no_tocar)" | tr ' ' '\n' | sed '/^$/d' | paste -sd'|' -)
  { for pat in "${PATRONES_KILL[@]}"; do pgrep -f -- "$pat"; done
    pgrep -f -- "${PROYECTO}/motor"
    pids_ffmpeg_proyecto; } 2>/dev/null | grep -vE "^(${no_tocar_regex})$" | sort -u
}

verificar_parada() {
  local titulo="$1" svc vivos
  log "${titulo}"
  for svc in "${SERVICIOS[@]}"; do
    printf '[reset]   %-20s %s\n' "${svc}" "$(systemctl is-active "${svc}" 2>/dev/null || true)"
  done
  vivos="$(vivos_rf)"
  if [[ -n "${vivos}" ]]; then
    log "  ATENCIÓN: procesos RF aún vivos:"
    for p in ${vivos}; do printf '[reset]   PID %s: %s\n' "${p}" "$(tr '\0' ' ' < "/proc/${p}/cmdline" 2>/dev/null)"; done
    return 1
  fi
  log "  0 procesos RF vivos. Parada total confirmada."
  return 0
}

# Guarda anti-trampa (2026-09-29): el reset vacía la galería (face_enc_v2) y las
# tablas. Si RF_AUTOENROLL_NEW queda inactivo, ningún verdict puede ser un
# `match` confirmado y el clasificador no crearía NUNCA identidades: el panel de
# Visitantes quedaría vacío para siempre. Se asegura el flag activo en `.env`
# ANTES de rearrancar los servicios (copia de seguridad del `.env` incluida).
asegurar_autoenroll() {
  local envf="${PROYECTO}/.env" actual tmp bak
  if [[ ! -f "${envf}" ]]; then
    log "  AVISO: ${envf} no existe; no se puede asegurar RF_AUTOENROLL_NEW"
    return 0
  fi
  actual="$(grep -E '^RF_AUTOENROLL_NEW=' "${envf}" 2>/dev/null | tail -1 \
            | cut -d= -f2- | tr -d " \t\"'")"
  case "${actual,,}" in
    1|true|yes|on|si|sí) log "  RF_AUTOENROLL_NEW ya activo (=${actual})"; return 0 ;;
  esac
  if [[ ${DRY_RUN} -eq 1 ]]; then
    log "  (dry-run) activaría RF_AUTOENROLL_NEW=1 en ${envf}"
    return 0
  fi
  bak="${envf}.bak-$(date +%Y%m%d%H%M%S)"
  cp -p "${envf}" "${bak}"
  tmp="$(mktemp)"
  if grep -qE '^RF_AUTOENROLL_NEW=' "${envf}"; then
    sed -E 's/^RF_AUTOENROLL_NEW=.*/RF_AUTOENROLL_NEW=1/' "${envf}" > "${tmp}"
  else
    cp "${envf}" "${tmp}"
    printf '\nRF_AUTOENROLL_NEW=1\n' >> "${tmp}"
  fi
  chown --reference="${envf}" "${tmp}" 2>/dev/null || true
  chmod --reference="${envf}" "${tmp}" 2>/dev/null || true
  mv "${tmp}" "${envf}"
  log "  RF_AUTOENROLL_NEW activado (=1); copia previa en ${bak}"
}

# Verificación de que el flag efectivo queda activo tras la guarda (lee el .env
# con el MISMO parser que el motor, vía motor.core.env).
verificar_autoenroll() {
  local val
  val="$(cd "${PROYECTO}" && motor/venv/bin/python -c \
      'from motor.core.env import get_bool; print(1 if get_bool(".", "RF_AUTOENROLL_NEW", False) else 0)' \
      2>/dev/null || true)"
  if [[ "${val}" == "1" ]]; then
    log "  verificación: RF_AUTOENROLL_NEW efectivo = 1 (el clasificador sí enrolará)"
  else
    log "  AVISO: RF_AUTOENROLL_NEW efectivo = '${val:-?}' (revisar ${PROYECTO}/.env)"
  fi
}

# =============================================================================
# FASE A2 — matar TODOS los procesos RF (hijos/huérfanos/ffmpeg que systemd no cubre)
# =============================================================================
log "FASE A2: matando todos los procesos RF del proyecto..."
cmd "Matar procesos RF" matar_procesos

if [[ ${DRY_RUN} -eq 0 ]]; then
  # Evidencia visible de que TODO quedó parado (no solo los servicios systemd).
  if ! verificar_parada "FASE A2b: verificación de parada total"; then
    log "  reintentando matar procesos residuales..."
    cmd "Re-matar procesos RF" matar_procesos
    verificar_parada "FASE A2b: re-verificación de parada total" \
      || die "quedan procesos RF vivos; abortado antes de tocar datos"
  fi

  # --hold N: pausa con re-verificación (prueba de que nada se autola en solitario).
  if (( HOLD > 0 )); then
    log "FASE A2c: --hold ${HOLD}s — se re-verificará que todo sigue caído..."
    while (( HOLD > 0 )); do
      printf '[reset]   esperando... %ss\r' "${HOLD}"
      sleep 1; HOLD=$((HOLD-1))
    done
    printf '\n'
    verificar_parada "FASE A2c: verificación tras la pausa" \
      || die "algo se levantó durante --hold; abortado antes de tocar datos"
  fi
fi

# =============================================================================
# FASE B — vaciar BD (tablas de datos)
# =============================================================================
log "FASE B: vaciando tablas de datos en BD ${BD_NAME}..."

if [[ ${DRY_RUN} -eq 1 ]]; then
  for t in "${TABLAS_DATOS[@]}"; do log "  (dry-run) TRUNCATE ${t}"; done
else
  # Solo trunca las tablas que EXISTAN (esquemas más viejos pueden no tener
  # foto_audits/foto_audit_events, etc. — no debe abortar el reset)
  inlist=""
  for t in "${TABLAS_DATOS[@]}"; do inlist+="'${t}',"; done
  inlist="${inlist%,}"
  existentes=$("${MYSQL[@]}" -N -e \
    "SELECT TABLE_NAME FROM information_schema.TABLES
     WHERE TABLE_SCHEMA='${BD_NAME}'
       AND TABLE_NAME IN (${inlist});" 2>/dev/null)
  # Construye cada TRUNCATE como sentencia propia terminada en ';'
  truncs=()
  for t in "${TABLAS_DATOS[@]}"; do
    if grep -qx "${t}" <<< "${existentes}"; then
      truncs+=( "TRUNCATE TABLE ${t};" )
    else
      log "  (tabla no existe, omitida) ${t}"
    fi
  done
  printf '%s\n' "SET FOREIGN_KEY_CHECKS=0;" \
    "${truncs[@]}" \
    "SET FOREIGN_KEY_CHECKS=1;" \
    | "${MYSQL[@]}" "${BD_NAME}" \
    || die "fallo vaciando BD"
  # Verificación
  verificacion=$("${MYSQL[@]}" -N -e \
    "SELECT CONCAT(t.tab,'=',t.c) FROM (
       SELECT 'personas' tab,COUNT(*) c FROM ${BD_NAME}.personas
       UNION ALL SELECT 'videos',COUNT(*) FROM ${BD_NAME}.videos
       UNION ALL SELECT 'fotos',COUNT(*) FROM ${BD_NAME}.fotos
       UNION ALL SELECT 'estancias',COUNT(*) FROM ${BD_NAME}.estancias
       UNION ALL SELECT 'cruces_lineas',COUNT(*) FROM ${BD_NAME}.cruces_lineas
     ) t;" 2>/dev/null)
  # F4: si la BD ya tiene avistamientos, deben quedar a cero. Se comprueba
  # aparte porque es una tabla que puede no existir en instalaciones viejas.
  if "${MYSQL[@]}" -N -e "SELECT 1 FROM information_schema.TABLES
        WHERE TABLE_SCHEMA='${BD_NAME}' AND TABLE_NAME='avistamientos'" \
        2>/dev/null | grep -q 1; then
    verificacion+=" avistamientos=$("${MYSQL[@]}" -N -e \
      "SELECT COUNT(*) FROM ${BD_NAME}.avistamientos" 2>/dev/null || echo NA)"
    verificacion+=" asignaciones=$("${MYSQL[@]}" -N -e \
      "SELECT COUNT(*) FROM ${BD_NAME}.asignaciones_historial" 2>/dev/null || echo NA)"
  fi
  log "  verificación: ${verificacion}"
fi

# -----------------------------------------------------------------------------
# SuperServer: elimina peticiones y retornos SOLO de esta instancia
# -----------------------------------------------------------------------------
limpiar_superserver() {
  local project="${PROJECT_ID}"
  local spool="${RF_SPOOL_DIR:-/var/lib/taildeck/spool}"
  local returns="/var/lib/taildeck/returns/${project}"
  local args=(--project "${project}" --purge-returns)
  [[ ${DRY_RUN} -eq 1 ]] && args+=(--dry-run)

  # 1) Cancelar jobs activos y borrar retornos del proyecto en el control plane.
  #    El wrapper decide local vs SSH; nunca toca otros proyectos.
  log "  SuperServer: cancelando jobs y retornos de '${project}'"
  if ! bash "${PROYECTO}/deploy/td_cancel.sh" "${args[@]}"; then
    log "  AVISO: no se pudo cancelar/limpiar la cola de '${project}' (se continúa)"
  fi
  [[ ${DRY_RUN} -eq 1 ]] && return 0

  # 2) Peticiones pendientes en el spool de ESTA casa.
  local n=0 f
  if [[ -d "${spool}" ]]; then
    for f in "${spool}"/*.json "${spool}"/*.json.tmp; do
      [[ -e "$f" ]] || continue
      if grep -q "\"project\"[[:space:]]*:[[:space:]]*\"${project}\"" "$f" 2>/dev/null; then
        rm -f "$f"; n=$((n+1))
      fi
    done
  fi

  # 3) Retornos locales de la casa (entrega por SSH del control plane).
  if [[ -d "${returns}" ]]; then
    rm -rf "${returns}"
    log "  SuperServer: ${n} peticiones y ${returns} eliminados"
  else
    log "  SuperServer: ${n} peticiones eliminadas (sin directorio de retornos)"
  fi
}

# =============================================================================
# FASE C — borrar la memoria/caras del motor
# =============================================================================
log "FASE C: borrando galería y datos del motor..."
for r in "${RUTAS_BORRAR[@]}"; do
  ruta="${PROYECTO}/${r}"
  if [[ -e "${ruta}" ]]; then
    cmd "Borrar ${r}" rm -rf "${ruta}"
  else
    log "  (no existe) ${r}"
  fi
done
# Limpiar peticiones/retornos pendientes de esta instancia en SuperServer.
limpiar_superserver

# Recrear directorios base que el motor espera como raíz de local
cmd "Recrear ${PROYECTO}/motor/jobs" mkdir -p "${PROYECTO}/motor/jobs"
cmd "Recrear ${PROYECTO}/motor/caras/${LOCAL_ID}"  mkdir -p "${PROYECTO}/motor/caras/${LOCAL_ID}"
cmd "Recrear ${PROYECTO}/motor/videos/${LOCAL_ID}" mkdir -p "${PROYECTO}/motor/videos/${LOCAL_ID}"
cmd "Recrear ${PROYECTO}/motor/videos_archivo/${LOCAL_ID}" mkdir -p "${PROYECTO}/motor/videos_archivo/${LOCAL_ID}"
# Fotos publicadas del panel: el clasificador la autocrea, pero la dejamos lista
# para que Apache sirva el directorio aunque aún no haya capturas.
cmd "Recrear ${PROYECTO}/admin/caras_procesadas" mkdir -p "${PROYECTO}/admin/caras_procesadas"
# Cola de marcadores del detector: vacía y con permisos de escritura (php-fpm).
cmd "Recrear ${PROYECTO}/aux" mkdir -p "${PROYECTO}/aux"
cmd "Permisos ${PROYECTO}/aux" chmod 777 "${PROYECTO}/aux"
# Logs del pipeline: directorio limpio (lo usan ffmpeg/procesa_video para >>).
cmd "Recrear ${PROYECTO}/motor/logs" mkdir -p "${PROYECTO}/motor/logs"
# Ficheros auxiliares por hilo del runtime: vacío y escribible por php-fpm.
cmd "Recrear ${PROYECTO}/libs/threads_files_aux" mkdir -p "${PROYECTO}/libs/threads_files_aux"
cmd "Permisos ${PROYECTO}/libs/threads_files_aux" chmod 777 "${PROYECTO}/libs/threads_files_aux"

# aux/ ya se ha borrado entero en FASE C (markers, contadores .intentos y logs
# procesar_*.txt), así que no quedan slot-markers huérfanos que saturarían
# CONFIG_LIMITE_VIDEOS/CONFIG_LIMITE_ARCHIVA. La recreamos vacía arriba.

# --- Verificación: la configuración debe ser idéntica tras el reset -----------
if [[ ${DRY_RUN} -eq 0 ]]; then
  CONFIG_FP_AFTER="$(config_fingerprint)"
  if [[ "${CONFIG_FP_AFTER}" != "${CONFIG_FP_BEFORE}" ]]; then
    die "la configuración cambió durante el reset (antes=${CONFIG_FP_BEFORE} despues=${CONFIG_FP_AFTER})"
  fi
  log "configuración preservada: ${CONFIG_FP_AFTER}"
fi

# =============================================================================
# FASE D — rearrancar servicios y timers (encendido total desde cero)
# =============================================================================
if [[ ${NO_AUTOENROLL_GUARD} -eq 1 ]]; then
  log "FASE D: guarda RF_AUTOENROLL_NEW omitida (--no-autoenroll-guard)"
else
  log "FASE D: asegurando RF_AUTOENROLL_NEW (guarda anti-trampa)..."
  asegurar_autoenroll
  verificar_autoenroll
fi

if [[ ${NO_START} -eq 1 ]]; then
  # --no-start: el purge ya dejó todo parado; NO se reenciende nada. Se
  # deshabilitan las units para que un reboot o un deploy no las reactive.
  log "FASE D: --no-start → motor APAGADO (units deshabilitadas)."
  for svc in "${SERVICIOS[@]}" "${STOP_EXTRA[@]}"; do
    cmd "Deshabilitar ${svc}" systemctl disable "${svc}" 2>/dev/null || true
    cmd "Limpiar fallo ${svc}" systemctl reset-failed "${svc}" 2>/dev/null || true
  done
  for t in rf-calibra.timer rf-vigilar-deriva.timer rf-reprocesa.timer; do
    cmd "Deshabilitar ${t}" systemctl disable "${t}" 2>/dev/null || true
  done
  # El "En Directo" debe seguir disponible con el motor apagado.
  cmd "Asegurar ${LIVE_SERVICE}" systemctl enable --now "${LIVE_SERVICE}" 2>/dev/null || true
  if [[ ${DRY_RUN} -eq 0 ]]; then
    log "FASE D2: estado de los servicios (deben quedar inactivos salvo ${LIVE_SERVICE}):"
    for svc in "${SERVICIOS[@]}" "${LIVE_SERVICE}"; do
      printf '[reset]   %-20s %s\n' "${svc}" \
        "$(systemctl is-active "${svc}" 2>/dev/null || true)"
    done
  fi
  log "Reset completado (motor APAGADO, ${LIVE_SERVICE} activo). Reencender: deploy/rf_power.sh on"
  [[ ${DRY_RUN} -eq 1 ]] && log "DRY-RUN: nada se ha modificado."
  exit 0
fi

log "FASE D: rearrancando servicios y timers..."
# Restaurar el modo que tenía la instancia antes del reset (p. ej. ojos usa
# `superserver`): la FASE A lo puso en `local` para frenar bridges tardíos. Con
# --no-start se deja en local para que rf_power.sh on lo restaure al encender.
if [[ -f "${PREV_FILE}" ]]; then
  MODO_PREV="$(cat "${PREV_FILE}" 2>/dev/null | tr -d ' \t\r\n' || true)"
  if [[ "${MODO_PREV}" == "superserver" || "${MODO_PREV}" == "local" ]]; then
    cmd "Restaurar modo ${MODO_PREV}" sh -c "printf '%s\\n' '${MODO_PREV}' > '${MODE_FILE}'"
    cmd "Limpiar modo previo" rm -f "${PREV_FILE}"
  fi
fi
# 2026-12-04: con el pipeline de stream en `authority`, rf-stream RECHAZA
# arrancar si hay productores legacy vivos ("modo authority rechazado: hay
# procesos legacy del motor activos"). El reset los reencendía y el arranque
# fallaba (rc=1, dos veces corregido a mano). Se consulta el `.env` y se dejan
# apagados y deshabilitados.
STREAM_MODE="$(grep -E "^RF_STREAM_MODE=" "${ENV_FILE}" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '[:space:]')"
# Solo hay autoridad real de stream si `rf-stream` está habilitado o activo.
# En ojos el .env hereda RF_STREAM_MODE=authority pero rf-stream está
# deshabilitado (sus cámaras son MJPEG y el stream solo admite RTSP); si aquí
# se aplicara la regla de authority a ciegas, el reset dejaría apagado el
# pipeline legacy de captura/clasificación que ojos sí necesita.
STREAM_AUTHORITY=0
if [[ "${STREAM_MODE}" == "authority" ]] && \
   { systemctl is-enabled --quiet rf-stream 2>/dev/null || \
     systemctl is-active --quiet rf-stream 2>/dev/null; }; then
  STREAM_AUTHORITY=1
fi
# OJO: `rf-clasificador` NO es legacy: es el INGESTOR a BD
# (clasificadorV2.php) que crea personas/estancias/fotos a partir de los crops
# que publica rf-stream. Debe seguir activo. Los productores legacy que el
# guard de `authority` rechaza son guarda_movimientosV3.py / procesa_video.py /
# clasificador.py, que corren bajo rf-capturador/rf-detector/rf-clasificador-serve.
LEGACY=(rf-capturador rf-detector rf-conciliador rf-vinculador \
        rf-alarmador rf-pipeline rf-panel-control rf-clasificador-serve)
INSTANCIA="$(grep -E "^RF_INSTANCE=" "${ENV_FILE}" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '[:space:]')"
for svc in "${SERVICIOS[@]}"; do
  # ojos captura por MJPEG a través del bridge: rf-stream (solo RTSP) no aplica
  # y debe quedar apagado/deshabilitado tras el reset.
  if [[ "${svc}" == "rf-stream" && "${INSTANCIA}" == "ojos" ]]; then
    cmd "Standby rf-stream (ojos: cámaras MJPEG)" systemctl disable --now rf-stream 2>/dev/null || true
    continue
  fi
  if [[ "${STREAM_AUTHORITY}" == "1" ]]; then
    skip=0
    for legacy in "${LEGACY[@]}"; do
      [[ "${svc}" == "${legacy}" ]] && skip=1 && break
    done
    if [[ ${skip} -eq 1 ]]; then
      cmd "Standby ${svc} (authority: producer legacy off)" systemctl disable --now "${svc}" 2>/dev/null || true
      continue
    fi
  fi
  cmd "Habilitar ${svc}" systemctl enable "${svc}" 2>/dev/null || true
  cmd "Arrancar ${svc}" systemctl restart "${svc}" 2>/dev/null || true
done
# Rearmar los timers de one-shots (rf-calibra, rf-vigilar-deriva, rf-reprocesa).
for t in rf-calibra.timer rf-vigilar-deriva.timer rf-reprocesa.timer; do
  if systemctl list-unit-files "${t}" >/dev/null 2>&1; then
    cmd "Rearmar ${t}" systemctl enable --now "${t}" 2>/dev/null || true
  fi
done
cmd "Asegurar ${LIVE_SERVICE}" systemctl enable --now "${LIVE_SERVICE}" 2>/dev/null || true

# Evidencia del arranque limpio: PID y hora de arranque de cada servicio.
if [[ ${DRY_RUN} -eq 0 ]]; then
  log "FASE D2: estado de los servicios rearrancados:"
  for svc in "${SERVICIOS[@]}"; do
    printf '[reset]   %-20s %-8s pid=%-8s since=%s\n' "${svc}" \
      "$(systemctl is-active "${svc}" 2>/dev/null || true)" \
      "$(systemctl show "${svc}" -p MainPID --value 2>/dev/null || true)" \
      "$(systemctl show "${svc}" -p ActiveEnterTimestamp --value 2>/dev/null || true)"
  done
fi

log "Reset completado. Verificar con: systemctl status rf-* y el panel web."
[[ ${DRY_RUN} -eq 1 ]] && log "DRY-RUN: nada se ha modificado."
# 2026-12-04: el script terminaba con un `[[ ... ]] && log ...` que, cuando
# DRY_RUN=0, devuelve 1 y hacía que reset_all.sh reportara "ALGUN RESET FALLÓ"
# con todo correcto. El éxito se declara explícitamente.
exit 0
