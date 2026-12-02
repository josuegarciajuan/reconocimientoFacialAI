#!/usr/bin/env bash
# =============================================================================
# stream_identity_check.sh — verificación rápida de la identidad autónoma.
#
# Imprime un JSON con el estado que importa para saber si el sistema está
# clasificando solo (sin bandeja manual) y si la galería crece de forma sana.
#
# Uso:  bash deploy/stream_identity_check.sh [--ruta DIR] [--local N]
#
# Campos:
#   personas, fotos, estancias, cruces  → BD del local
#   galeria_personas, galeria_encodings → face_enc_v2
#   provisionales_pendientes            → cola de consolidación
#   publicaciones                       → ledger del sink (aplicadas)
#   ficheros_revision                   → DEBE ser 0 (bandeja retirada)
#   identity                            → contadores del servicio en el estado
#   health                              → estado del pipeline
# =============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL=1
while [ $# -gt 0 ]; do
    case "$1" in
        --ruta) DIR="$2"; shift ;;
        --local) LOCAL="$2"; shift ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "flag desconocida: $1" >&2; exit 2 ;;
    esac
    shift
done

PY="${DIR}/motor/venv/bin/python"
[ -x "$PY" ] || PY=python3

cd "$DIR"
"$PY" - "$DIR" "$LOCAL" <<'PY'
import json
import os
import sys

ruta, local = sys.argv[1], str(sys.argv[2])
out = {}

# --- BD (si hay cliente php/mysql disponible) ---------------------------------
sql = ("SELECT (SELECT COUNT(*) FROM personas), (SELECT COUNT(*) FROM fotos), "
       "(SELECT COUNT(*) FROM estancias), (SELECT COUNT(*) FROM cruces_lineas)")
try:
    from motor.core.photos import _mysql
    row = _mysql(ruta, sql)[0].split("\t")
    out["personas"], out["fotos"], out["estancias"], out["cruces"] = [int(v) for v in row]
except Exception as exc:  # noqa: BLE001
    out["bd_error"] = str(exc)[:200]

# --- galería ----------------------------------------------------------------
try:
    from motor.core.config import Config
    from motor.core.store import FaceStore

    cfg = Config.from_env(ruta)
    store = FaceStore(os.path.join(ruta, "motor", "bbdd_reconocimiento", local,
                                   "face_enc_v2"),
                      max_per_person=cfg.max_encodings_per_person)
    personas = store.persons()
    out["galeria_personas"] = len(personas)
    out["galeria_encodings"] = sum(store.count(c) for c in personas)
except Exception as exc:  # noqa: BLE001
    out["galeria_error"] = str(exc)[:200]

# --- consolidación ----------------------------------------------------------
try:
    from motor.consolidar_nacidos import pending_count

    out["provisionales_pendientes"] = pending_count(ruta, local)
except Exception as exc:  # noqa: BLE001
    out["consolidacion_error"] = str(exc)[:200]

# --- publicaciones ----------------------------------------------------------
ledger = os.path.join(ruta, "motor", "stream_published", f"{local}.jsonl")
try:
    with open(ledger, encoding="utf-8") as fh:
        out["publicaciones"] = sum(1 for ln in fh if ln.strip())
except OSError:
    out["publicaciones"] = 0

# --- bandeja retirada -------------------------------------------------------
rev = os.path.join(ruta, "motor", "revision", local)
n = 0
for _root, _dirs, files in os.walk(rev):
    n += sum(1 for f in files if f.lower().endswith(".jpg"))
out["ficheros_revision"] = n

# --- estado del pipeline ----------------------------------------------------
try:
    with open(os.path.join(ruta, "motor", "logs", "stream_status.json"),
              encoding="utf-8") as fh:
        st = json.load(fh)
    out["health"] = (st.get("health") or {}).get("state")
    inf = st.get("inference") or {}
    out["identity"] = {
        "faces": inf.get("faces"),
        "matches": inf.get("matches"),
        "provisional": inf.get("provisional"),
        "discarded": inf.get("discarded"),
        "deferred": inf.get("deferred"),
    }
    out["consolidation"] = st.get("consolidation")
except OSError as exc:
    out["status_error"] = str(exc)[:200]

print(json.dumps(out, ensure_ascii=False, indent=2))
PY
