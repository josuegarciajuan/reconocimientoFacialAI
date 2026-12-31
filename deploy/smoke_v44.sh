#!/usr/bin/env bash
# =============================================================================
# smoke_v44.sh — verificacion post-deploy de solo lectura (V4.4 U08.01, V4.5 F00.04,
# V4.6 F02/A12).
#
# Verifica:
#   - SHA de main == origin/main == HEAD local (ojos) == HEAD prod (mail);
#   - marcador fuera de git del ultimo despliegue (SHA y marca de tiempo);
#   - servicios OBLIGATORIOS segun ROL de cada instancia activos;
#   - procesos arrancados DESPUES del despliegue (sin codigo obsoleto);
#   - flags efectivos del PROCESO EN MARCHA (stream_status) o de la config
#     efectiva verificada, con valores esperados (no informativo: falla);
#   - timer de monitorizacion activo y muestra reciente con metricas reales;
#   - coherencia de generacion tras el arranque.
# Sale con codigo != 0 ante cualquier incumplimiento obligatorio.
# La ausencia momentanea de personas o cobertura NO provoca fallo.
# =============================================================================
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${DIR}/.env"
REPORT_DIR="/root/.opencode/rf-v45-run"
mkdir -p "$REPORT_DIR" 2>/dev/null || true
REPORT="${REPORT_DIR}/smoke-last.txt"
: > "$REPORT" 2>/dev/null || true
METRICS_FILE="${RF_METRICS_FILE:-/var/lib/rf-v45-metrics/metricas.jsonl}"

if [ -f "$DIR/deploy/rf_deploy_marker.sh" ]; then
    # shellcheck source=/dev/null
    . "$DIR/deploy/rf_deploy_marker.sh"
fi
marker_get_local() {
    # $1 = rol, $2 = clave
    if declare -F rf_marker_get >/dev/null 2>&1; then
        rf_marker_get "$1" "$2" || true
    fi
}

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
ORIGIN_SHA="$(git -C "$DIR" rev-parse --verify -q origin/main 2>/dev/null || true)"
LOCAL_SHA="$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)"
log "smoke_v44 $(date -u +%Y-%m-%dT%H:%M:%SZ)"
log "main=$MAIN_SHA"
log "origin/main=$ORIGIN_SHA"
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

# Flags esperados (V4.6): integridad ON, asistencia HQ DIRECTA ON, sombra OFF,
# fusion retroactiva de singletons OFF (prohibida por el propietario).
EXPECTED_FLAGS="purity_quarantine_veto=1 merge_impure_dst_guard=1 merge_side_moving=1 hq_identity_assist=1 hq_assist_require_hq_offer=1 hq_assist_require_same_track=1 hq_assist_shadow=0 merge_singleton_same_cam=0"
# V4.7 B07: componentes de captura de caras pequenas/lejanas/borrosas activos en
# el pipeline de stream (ambos locales) sin listas por camara.
EXPECTED_CAPTURE="multiscale_detect=1 ae_enabled=1 ae=1 ae_shadow=0 retro_buffer=1 rescue=1 rescue_fusion=1 keep_low_quality=1 preserve_native_resolution=1 best_photo_v3=1 hq_history=1"
# V4.7 B06: tolerancia estrecha (s) del arranque de procesos frente al marcador.
PROC_TOL=5

check_flags_expected() {  # $1=prefijo $2=salida "k=v ..." $3=obligatorio(0/1) $4=lista
    local pfx="$1" got="$2" oblig="${3:-0}" list="${4:-$EXPECTED_FLAGS}" kv k v exp
    log "[smoke] $pfx flags_efectivos: ${got:-no_verificado}"
    if [ -z "$got" ]; then
        [ "$oblig" = "1" ] && fail "$pfx flags efectivos NO verificables en el proceso en marcha"
        return 0
    fi
    CHECKS=$((CHECKS+1))
    for kv in $list; do
        k="${kv%%=*}"; exp="${kv#*=}"
        v="$(printf '%s\n' $got | sed -n "s/^${k}=//p" | head -1)"
        if [ -z "$v" ]; then
            fail "$pfx flag $k ausente en la configuracion efectiva"
        elif [ "$v" != "$exp" ]; then
            fail "$pfx flag $k=$v != esperado $exp"
        fi
    done
}

# --- SHA obligatorio --------------------------------------------------------
if [ -z "$MAIN_SHA" ]; then
    fail "no se pudo determinar el SHA de main"
fi
if [ -n "$ORIGIN_SHA" ] && [ -n "$MAIN_SHA" ] && [ "$ORIGIN_SHA" != "$MAIN_SHA" ]; then
    fail "origin/main ($ORIGIN_SHA) != main ($MAIN_SHA)"
fi
if [ -z "$LOCAL_SHA" ]; then
    fail "no se pudo determinar el SHA local (ojos)"
elif [ -n "$MAIN_SHA" ] && [ "$LOCAL_SHA" != "$MAIN_SHA" ]; then
    fail "ojos: HEAD local ($LOCAL_SHA) != main ($MAIN_SHA)"
else
    CHECKS=$((CHECKS+1))
fi

# --- ojos (local, rol personal: pipeline clasico + MJPEG) -------------------
for s in rf-stream rf-stream-viavalentia; do
    st="$(systemctl is-active "$s" 2>/dev/null || true)"
    log "[smoke] ojos $s=$st (standby por diseno, no exigido)"
done

OJO_CAPT_EN="$(systemctl is-enabled rf-capturador 2>/dev/null || true)"
OJO_CAPT_AC="$(systemctl is-active rf-capturador 2>/dev/null || true)"
LOCAL_REQUIRED=""
STANDBY_LOCAL=0
if [ "$OJO_CAPT_EN" = "disabled" ] && [ "$OJO_CAPT_AC" != "active" ]; then
    log "[smoke] ojos motor en standby intencionado (rf-capturador disabled+inactive)"
    LOCAL_REQUIRED="rf-live"
    STANDBY_LOCAL=1
    require_active "ojos" rf-live
else
    LOCAL_REQUIRED="rf-capturador rf-detector rf-clasificador rf-clasificador-serve rf-photo rf-pipeline rf-live rf-vinculador"
    require_active "ojos" rf-capturador rf-detector rf-clasificador \
        rf-clasificador-serve rf-photo rf-pipeline rf-live rf-vinculador
fi

# --- V4.6 F02: marcador local de despliegue (ojos) --------------------------
LOCAL_MARKER_SHA="$(marker_get_local ojos sha)"
LOCAL_MARKER_TS="$(marker_get_local ojos restart_ts)"
[ -n "$LOCAL_MARKER_TS" ] || LOCAL_MARKER_TS="$(marker_get_local ojos ts)"
if [ -n "$LOCAL_MARKER_SHA" ]; then
    log "[smoke] ojos marcador_despliegue=${LOCAL_MARKER_SHA:0:7} ts=${LOCAL_MARKER_TS:-?}"
    CHECKS=$((CHECKS+1))
    if [ -n "$MAIN_SHA" ] && [ "$LOCAL_MARKER_SHA" != "$MAIN_SHA" ]; then
        fail "ojos: marcador desplegado ($LOCAL_MARKER_SHA) != main ($MAIN_SHA)"
    fi
fi

# --- V4.6 F02: procesos arrancados DESPUES del despliegue (ojos) ------------
proc_start_epoch() {  # $1=servicio -> epoch (acepta numero o fecha systemd)
    local raw ep
    raw="$(systemctl show -p ActiveEnterTimestamp --value "$1" 2>/dev/null | head -1 || true)"
    raw="$(printf '%s' "$raw" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
    case "$raw" in
        ''|*[!0-9.]*) ep="$(date -d "$raw" +%s 2>/dev/null || true)" ;;
        *) ep="$raw" ;;
    esac
    printf '%s' "$ep"
}
LOCAL_MARKER_SVC="$(marker_get_local ojos services)"
LOCAL_MARKER_HAS_SVC=0
if declare -F rf_marker_path >/dev/null 2>&1 && grep -q '^services=' "$(rf_marker_path ojos)" 2>/dev/null; then
    LOCAL_MARKER_HAS_SVC=1
fi
if [ -n "$LOCAL_MARKER_TS" ]; then
    CHECKS=$((CHECKS+1))
    for s in $LOCAL_REQUIRED; do
        # V4.12: despliegue selectivo. Si el marcador anota qué servicios se
        # reiniciaron, solo se exige arranque posterior a esos; si la lista
        # está presente y vacía, no se reinició ninguno (cambio web/docs).
        if [ "$LOCAL_MARKER_HAS_SVC" = "1" ]; then
            if [ -z "$LOCAL_MARKER_SVC" ]; then
                continue
            fi
            case " $LOCAL_MARKER_SVC " in
                *" $s "*) : ;;
                *) continue ;;
            esac
        fi
        ep="$(proc_start_epoch "$s")"
        case "$ep" in
            ''|*[!0-9.]*) fail "ojos: no se pudo verificar el arranque de $s (codigo obsoleto?)" ;;
            *)
                if [ "${ep%.*}" -lt "$((LOCAL_MARKER_TS - PROC_TOL))" ]; then
                    fail "ojos: $s arranco antes del despliegue (${ep%.*} < ${LOCAL_MARKER_TS})"
                fi
                ;;
        esac
    done
fi

# --- V4.6 F11: flags efectivos del proceso en marcha (ojos) ----------------
CFG_PY='
import json, glob, os, sys
root = sys.argv[1]
keys = ("purity_quarantine_veto","merge_impure_dst_guard","merge_side_moving",
        "hq_identity_assist","hq_assist_require_hq_offer",
        "hq_assist_require_same_track","hq_assist_shadow",
        "merge_singleton_same_cam",
        "multiscale_detect","ae_enabled","ae","ae_shadow","retro_buffer",
        "rescue","rescue_fusion","keep_low_quality",
        "preserve_native_resolution","best_photo_v3","hq_history")
vals = {}
src = "none"
mapping = {
  "RF_PURITY_QUARANTINE_VETO": "purity_quarantine_veto",
  "RF_MERGE_IMPURE_DST_GUARD": "merge_impure_dst_guard",
  "RF_MERGE_SIDE_MOVING": "merge_side_moving",
  "RF_HQ_IDENTITY_ASSIST": "hq_identity_assist",
  "RF_HQ_ASSIST_REQUIRE_HQ_OFFER": "hq_assist_require_hq_offer",
  "RF_HQ_ASSIST_REQUIRE_SAME_TRACK": "hq_assist_require_same_track",
  "RF_HQ_ASSIST_SHADOW": "hq_assist_shadow",
  "RF_MERGE_SINGLETON_SAME_CAM": "merge_singleton_same_cam",
  "RF_MULTISCALE_DETECT": "multiscale_detect",
  "RF_AE_ENABLED": "ae_enabled",
  "RF_AE": "ae",
  "RF_AE_SHADOW": "ae_shadow",
  "RF_F4_RETRO_BUFFER": "retro_buffer",
  "RF_RESCUE": "rescue",
  "RF_RESCUE_FUSION": "rescue_fusion",
  "RF_KEEP_LOW_QUALITY": "keep_low_quality",
  "RF_PRESERVE_NATIVE_RESOLUTION": "preserve_native_resolution",
  "RF_BEST_PHOTO_V3": "best_photo_v3",
  "RF_HQ_HISTORY": "hq_history",
}
# 1) effective_flags del proceso de stream (mail / stream_status*).
try:
    sts = sorted(glob.glob(os.path.join(root, "motor", "logs", "stream_status*.json")),
                 key=os.path.getmtime)
    if sts:
        with open(sts[-1], encoding="utf-8") as fh:
            st = json.load(fh)
        ef = st.get("effective_flags") or {}
        if isinstance(ef, dict) and isinstance(ef.get("rescue"), dict):
            flat = {}
            flat.update(ef)
            flat.update(ef.get("rescue") or {})
            ef = flat
        if isinstance(ef, dict):
            for rk, sk in mapping.items():
                if rk in ef:
                    v = ef[rk]
                    if isinstance(v, dict):
                        v = v.get("value")
                    vals[sk] = int(bool(v))
            if vals:
                src = "status"
except Exception:
    pass
# V4.8 C02: NO se fusionan ficheros runtime_flags de roles distintos en este
# script (eso mezclaba flags de photo/clasificador/pipeline). Los flags del
# pipeline clasico de ojos se verifican POR ROL con CFG_ROLE_PY mas abajo.
if vals:
    print(" ".join(f"{k}={vals[k]}" for k in keys if k in vals))
'
# V4.8 C02: flags efectivos POR ROL del proceso real (sin fusionar ficheros de
# roles distintos). Cada rol tiene su propio fichero runtime_flags y el smoke
# comprueba el que consume ese proceso. En clasico el rol `photo` consume la
# mejora adaptativa (RF_AE_*); `clasificador` y `pipeline` consumen la politica
# de identidad. Un fichero de otro rol nunca tapa un valor incorrecto.
CFG_ROLE_PY='
import json, os, sys, time
root, role = sys.argv[1], sys.argv[2]
try:
    min_started = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
except Exception:
    min_started = 0.0
keys = ("purity_quarantine_veto","merge_impure_dst_guard","merge_side_moving",
        "hq_identity_assist","hq_assist_require_hq_offer",
        "hq_assist_require_same_track","hq_assist_shadow",
        "merge_singleton_same_cam",
        "multiscale_detect","ae_enabled","ae","ae_shadow","retro_buffer",
        "rescue","rescue_fusion","keep_low_quality",
        "preserve_native_resolution","best_photo_v3")
vals = {}
# V4.8 C02: lectura DIRECTA del fichero del ROL (mismo contrato que
# runtime_flags.write_runtime_flags: {role,pid,started,flags}) y solo si el
# pid sigue vivo. No se fusionan ficheros de otros roles. Se espera un poco
# (arranque de procesos tras el reinicio) a que el fichero sea del proceso
# nuevo (started >= marcador).
for _intento in range(40):
    vals = {}
    try:
        path = os.path.join(root, "motor", "logs",
                            f"effective_flags_{role}.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        alive = False
        try:
            pid = int(data.get("pid"))
            os.kill(pid, 0)
            alive = pid > 0
        except Exception:
            alive = False
        try:
            started = float(data.get("started") or 0.0)
        except Exception:
            started = 0.0
        fresh = (min_started <= 0.0) or (started >= min_started - 5.0)
        if alive and fresh and str(data.get("role") or "") == str(role):
            fl = data.get("flags") or {}
            for k in keys:
                if k in fl:
                    vals[k] = int(bool(fl[k]))
            if "rescue" not in vals and "rescue_enabled" in fl:
                vals["rescue"] = int(bool(fl["rescue_enabled"]))
    except Exception:
        vals = {}
    if vals:
        break
    time.sleep(0.5)
if vals:
    print(" ".join(f"{k}={vals[k]}" for k in keys if k in vals))
'
FLAGS_OBLIG_LOCAL=0
if [ -n "$LOCAL_MARKER_SHA" ] && [ "$STANDBY_LOCAL" != "1" ]; then
    FLAGS_OBLIG_LOCAL=1
fi
CFG_OJOS_PHOTO="$(cd "$DIR" && python3 -c "$CFG_ROLE_PY" "$DIR" photo "${LOCAL_MARKER_TS:-0}" 2>/dev/null || true)"
CFG_OJOS_CLASIF="$(cd "$DIR" && python3 -c "$CFG_ROLE_PY" "$DIR" clasificador "${LOCAL_MARKER_TS:-0}" 2>/dev/null || true)"
CFG_OJOS_PIPE="$(cd "$DIR" && python3 -c "$CFG_ROLE_PY" "$DIR" pipeline "${LOCAL_MARKER_TS:-0}" 2>/dev/null || true)"
check_flags_expected "ojos/photo" "$CFG_OJOS_PHOTO" "$FLAGS_OBLIG_LOCAL" "$EXPECTED_FLAGS ae_enabled=1 ae=1 ae_shadow=0"
check_flags_expected "ojos/clasificador" "$CFG_OJOS_CLASIF" "$FLAGS_OBLIG_LOCAL" "$EXPECTED_FLAGS"
check_flags_expected "ojos/pipeline" "$CFG_OJOS_PIPE" "$FLAGS_OBLIG_LOCAL" "$EXPECTED_FLAGS"

# --- V4.12: captura REAL en marcha (no basta con el servicio `active`) -------
# El 29-dic rf-stream estuvo 18 h colgado con systemd en `active` y el smoke
# pasó. Ahora se exige estado fresco, latido de inferencia vivo y cámaras con
# fotogramas recientes en los locales que capturan.
CAPTURE_PY='
import json, os, sys, time
path = sys.argv[1]
try:
    mtime = os.path.getmtime(path)
    with open(path, encoding="utf-8") as fh:
        st = json.load(fh)
except Exception:
    print("SIN_ESTADO")
    raise SystemExit(0)
age = round(time.time() - mtime, 1)
hb = (st.get("heartbeat") or {}).get("inference_heartbeat_age_s")
cf = (st.get("heartbeat") or {}).get("cameras_con_frames_30s")
stop = bool((st.get("lifecycle") or {}).get("stopping"))
print(json.dumps({"age_s": age, "hb_s": hb, "cams": cf, "stopping": stop}))
'
check_capture() {  # $1=prefijo $2=salida
    local pfx="$1" out="$2"
    if [ -z "$out" ] || [ "$out" = "SIN_ESTADO" ]; then
        fail "$pfx sin estado de captura legible"
        return 0
    fi
    CHECKS=$((CHECKS+1))
    local bad
    bad="$(printf '%s' "$out" | python3 -c "import json,sys
d=json.load(sys.stdin); m=[]
if (d.get('age_s') or 1e9) > 300: m.append('estado_obsoleto')
hb=d.get('hb_s')
if hb is None or float(hb) > 180: m.append('inferencia_sin_latido')
cf=d.get('cams')
if cf is not None and int(cf) < 1: m.append('sin_camaras_con_frames')
print(','.join(m))" 2>/dev/null || echo error)"
    log "[smoke] $pfx captura_real=$out"
    [ -z "$bad" ] || fail "$pfx captura no saludable: $bad"
}
if [ -n "$LOCAL_MARKER_TS" ] && [ "$STANDBY_LOCAL" != "1" ] && [ -f "${DIR}/motor/logs/stream_status.json" ]; then
    check_capture "ojos" "$(python3 -c "$CAPTURE_PY" "${DIR}/motor/logs/stream_status.json" 2>/dev/null || true)"
fi

# --- mail (prod por SSH, rol laboral: pipeline stream) ----------------------
SSH=()
PROD_HOST="$(env_get RF_PROD_HOST)"
PROD_USER="$(env_get RF_PROD_SSH_USER root)"
PROD_PASS="$(env_get RF_PROD_SSH_PASS)"
PROD_PORT="$(env_get RF_PROD_SSH_PORT 22)"
PROD_PATH="$(env_get RF_PROD_PATH /root/reconocimientoFacial)"
MAIL_REQUIRED="rf-stream rf-stream-viavalentia rf-clasificador rf-photo rf-live"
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
    PROD_ORIGIN="$("${SSH[@]}" "git -C '$PROD_PATH' rev-parse --verify -q origin/main 2>/dev/null" 2>/dev/null || true)"
    if [ -n "$PROD_ORIGIN" ] && [ -n "$MAIN_SHA" ] && [ "$PROD_ORIGIN" != "$MAIN_SHA" ]; then
        fail "mail: origin/main ($PROD_ORIGIN) != main ($MAIN_SHA)"
    fi
    # Servicios obligatorios de laboral (pipeline stream).
    for s in $MAIL_REQUIRED; do
        CHECKS=$((CHECKS+1))
        st="$("${SSH[@]}" "systemctl is-active '$s' 2>/dev/null || true" 2>/dev/null || true)"
        log "[smoke] mail $s=$st (requerido)"
        if [ "$st" != "active" ]; then
            fail "mail servicio requerido inactivo: $s ($st)"
        fi
    done
    # Marcador de despliegue de laboral.
    MAIL_MARKER="$("${SSH[@]}" "cat '${RF_DEPLOY_MARKER_DIR:-/var/lib/rf-deploy}/laboral/last_deploy.txt' 2>/dev/null || true" 2>/dev/null || true)"
    MAIL_MARKER_SHA="$(printf '%s\n' "$MAIL_MARKER" | grep -m1 '^sha=' | cut -d= -f2- || true)"
    MAIL_MARKER_TS="$(printf '%s\n' "$MAIL_MARKER" | grep -m1 '^restart_ts=' | cut -d= -f2- || true)"
    [ -n "$MAIL_MARKER_TS" ] || MAIL_MARKER_TS="$(printf '%s\n' "$MAIL_MARKER" | grep -m1 '^ts=' | cut -d= -f2- || true)"
    if [ -n "$MAIL_MARKER_SHA" ]; then
        log "[smoke] mail marcador_despliegue=${MAIL_MARKER_SHA:0:7} ts=${MAIL_MARKER_TS:-?}"
        CHECKS=$((CHECKS+1))
        if [ -n "$MAIN_SHA" ] && [ "$MAIL_MARKER_SHA" != "$MAIN_SHA" ]; then
            fail "mail: marcador desplegado ($MAIL_MARKER_SHA) != main ($MAIN_SHA)"
        fi
        MAIL_MARKER_SVC="$(printf '%s\n' "$MAIL_MARKER" | grep -m1 '^services=' | cut -d= -f2- || true)"
        MAIL_MARKER_HAS_SVC=0
        if printf '%s\n' "$MAIL_MARKER" | grep -q '^services='; then
            MAIL_MARKER_HAS_SVC=1
        fi
        if [ -n "$MAIL_MARKER_TS" ]; then
            for s in $MAIL_REQUIRED; do
                # V4.12: despliegue selectivo: solo los servicios reiniciados
                # (lista vacía presente = no se reinició ninguno).
                if [ "$MAIL_MARKER_HAS_SVC" = "1" ]; then
                    if [ -z "$MAIL_MARKER_SVC" ]; then
                        continue
                    fi
                    case " $MAIL_MARKER_SVC " in
                        *" $s "*) : ;;
                        *) continue ;;
                    esac
                fi
                REMOTE_EP_CMD="raw=\$(systemctl show -p ActiveEnterTimestamp --value ${s} 2>/dev/null | head -1); raw=\$(printf '%s' \"\$raw\" | sed 's/^[[:space:]]*//;s/[[:space:]]*\$//'); case \"\$raw\" in ''|*[!0-9.]*) date -d \"\$raw\" +%s 2>/dev/null;; *) echo \"\$raw\";; esac"
                ep="$("${SSH[@]}" "$REMOTE_EP_CMD" 2>/dev/null || true | tr -d '[:space:]')"
                case "$ep" in
                    ''|*[!0-9.]*) fail "mail: no se pudo verificar el arranque de $s" ;;
                    *)
                        if [ "${ep%.*}" -lt "$((MAIL_MARKER_TS - PROC_TOL))" ]; then
                            fail "mail: $s arranco antes del despliegue (${ep%.*} < ${MAIL_MARKER_TS})"
                        fi
                        ;;
                esac
            done
        fi
    fi
    # V4.12: captura REAL en mail (estado fresco + latido + cámaras).
    MAIL_CAPT="$("${SSH[@]}" "python3 -c '$CAPTURE_PY' '$PROD_PATH/motor/logs/stream_status.json' 2>/dev/null || echo SIN_ESTADO" 2>/dev/null || true)"
    check_capture "mail" "$MAIL_CAPT"
    # Flags efectivos en mail.
    CFG_MAIL="$("${SSH[@]}" "cd '$PROD_PATH' && python3 -c '$CFG_PY' '$PROD_PATH' 2>/dev/null || true" 2>/dev/null || true)"
    if [ -n "$MAIL_MARKER_SHA" ]; then
        check_flags_expected "mail" "$CFG_MAIL" 1 "$EXPECTED_FLAGS $EXPECTED_CAPTURE"
    else
        check_flags_expected "mail" "$CFG_MAIL" 0 "$EXPECTED_FLAGS $EXPECTED_CAPTURE"
    fi
fi

# --- V4.5 F10 / V4.6: monitorizacion automatica (housekeeping en ambas) -----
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

# --- V4.6 F10: muestra reciente con metricas reales (si hay marcador) -------
METRICS_PY='
import json, os, sys, time
path = sys.argv[1]
try:
    mtime_ok = os.path.isfile(path)
except Exception:
    mtime_ok = False
if not mtime_ok:
    print("MISSING")
    raise SystemExit(0)
last = None
try:
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            last = m
except Exception:
    print("ERROR")
    raise SystemExit(0)
if not last:
    print("EMPTY")
    raise SystemExit(0)
age = time.time() - float(last.get("ts") or 0)
ests = last.get("establecimientos") or {}
ok_est = 0
for loc, est in ests.items():
    if not isinstance(est, dict):
        continue
    met = est.get("metricas") or {}
    has_met = isinstance(met, dict) and len(met) > 0
    nonzero = any(int(v or 0) > 0 for v in met.values()) if isinstance(met, dict) else False
    cams = est.get("camaras") or {}
    cams_pres = any(isinstance(c, dict) and c.get("presente")
                    for c in cams.values()) if isinstance(cams, dict) else False
    if est.get("presente") and str(est.get("generacion") or "") and has_met \
            and (nonzero or cams_pres):
        ok_est += 1
print(json.dumps({"age_s": round(age, 1), "establecimientos": len(ests),
                  "ok_est": ok_est, "sha": str(last.get("sha") or "")}))
'
check_metrics_fresh() {  # $1=prefijo $2=salida $3=obligatorio
    local pfx="$1" out="$2" oblig="${3:-0}"
    if [ "$out" = "MISSING" ] || [ -z "$out" ]; then
        [ "$oblig" = "1" ] && fail "$pfx monitorizacion sin muestra (archivo ausente)"
        return 0
    fi
    CHECKS=$((CHECKS+1))
    case "$out" in
        MISSING*) fail "$pfx monitorizacion sin muestra reciente" ; return 0 ;;
        EMPTY*|ERROR*) fail "$pfx monitorizacion sin datos legibles" ; return 0 ;;
    esac
    age="$(printf '%s' "$out" | python3 -c "import json,sys; d=json.load(sys.stdin); print(int(d.get('age_s', 1e9)))" 2>/dev/null || echo 999999)"
    okest="$(printf '%s' "$out" | python3 -c "import json,sys; d=json.load(sys.stdin); print(int(d.get('ok_est', 0)))" 2>/dev/null || echo 0)"
    # El timer de monitorizacion corre cada 15 min (antes cada 60 s: costaba
    # ~30 s al ~97 % de CPU por pasada en mail). Una muestra se considera
    # fresca hasta 20 min (1200 s); antes 300 s.
    if [ "${age:-999999}" -gt 1200 ]; then
        fail "$pfx muestra de monitorizacion obsoleta (${age}s)"
    fi
    if [ "${okest:-0}" -lt 1 ]; then
        fail "$pfx muestra de monitorizacion sin metrics reales/presente/generacion"
    fi
    if [ -n "${4:-}" ]; then
        msha="$(printf '%s' "$out" | python3 -c "import json,sys; print(json.load(sys.stdin).get('sha','') or '')" 2>/dev/null || true)"
        if [ -n "$msha" ] && [ "$msha" != "$4" ]; then
            fail "$pfx muestra de monitorizacion con SHA obsoleto ($msha != $4)"
        fi
    fi
}
if [ -n "$LOCAL_MARKER_SHA" ]; then
    M_LOCAL="$(python3 -c "$METRICS_PY" "$METRICS_FILE" 2>/dev/null || echo MISSING)"
    log "[smoke] ojos monitorizacion=$M_LOCAL"
    check_metrics_fresh "ojos" "$M_LOCAL" 1 "$MAIN_SHA"
fi
if [ "${#SSH[@]}" -gt 0 ] && [ -n "${MAIL_MARKER_SHA:-}" ]; then
    M_MAIL="$("${SSH[@]}" "python3 -c '$METRICS_PY' '$METRICS_FILE' 2>/dev/null || echo MISSING" 2>/dev/null || echo MISSING)"
    log "[smoke] mail monitorizacion=$M_MAIL"
    check_metrics_fresh "mail" "$M_MAIL" 1 "$MAIN_SHA"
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
if [ -d /root/.opencode/rf-v46-run ]; then
    cp -f "$REPORT" /root/.opencode/rf-v46-run/smoke-last.txt 2>/dev/null || true
fi
log "[smoke] resultado: $([ "$FAIL" -eq 0 ] && echo OK || echo FAIL) chequeos=$CHECKS"
exit "$FAIL"
