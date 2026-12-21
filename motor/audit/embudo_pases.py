#!/usr/bin/env python3
"""Embudo de captura del stream, POR CÁMARA (SOLO LECTURA).

Responde, cámara a cámara, dónde se pierde un pase entre el movimiento y la
publicación. Lee tres fuentes que ya existen en producción y no escribe nada:

  1. ``motor/logs/stream_status.json``  — estado del runner: eventos de
     movimiento por cámara, candidatos (aceptados/duplicados/llenos/shed) y
     contadores globales de inferencia/identidad.
  2. ``motor/stream_published/<local>.jsonl`` — ledger de publicaciones: una
     línea por decisión aplicada (``match``/``provisional``/``reinforce``) con
     cámara, ``event_id``, motivo, pose, tamaño de cara y scores.
  3. ``motor/stream_clips/<local>/<cam>/*.json`` — sidecars de los clips de
     evidencia: ``reasons`` incluye ``"face"`` cuando el evento tenía cara.

Con eso calcula, por cámara:

  - eventos de movimiento (status; si falta, eventos observados en sidecars),
  - eventos con cara (distinct ``event_id`` con ``"face"`` en ``reasons``),
  - caras decididas y decisiones por acción (``match``/``provisional``/
    ``reinforce``/``defer``/``discard``) con su motivo,
  - avistamientos publicados (``event_id`` distintos con verdict publicado),
  - ``recall_publicado = publicados / eventos_con_cara``.

Limitación conocida: el ledger solo registra decisiones PUBLICADAS. ``defer`` y
``discard`` nunca llegan al sink, así que sus totales reales se leen del estado
global (``inference.identity.defer_reasons``/``discard_reasons``) y se muestran
en la cabecera. En la tabla por cámara esas dos columnas solo se rellenan si el
ledger llegara a incluirlas (queda preparado para futuras versiones).

Uso:
    python3 -m motor.audit.embudo_pases --ruta . --local-id 1
    python3 -m motor.audit.embudo_pases --ruta . --local-id 1 --json
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import sys

from motor.audit import ventana as _v

ACCIONES = ("match", "provisional", "reinforce", "defer", "discard")
VERDICTOS_PUBLICADOS = ("match", "provisional", "reinforce")


# ---------------------------------------------------------------------------
# Lectura de fuentes (tolerante a ficheros ausentes o corruptos)
# ---------------------------------------------------------------------------


def _status_path(ruta: str, local_id: str = "1") -> str:
    """Ruta del estado del runner para el local (sin mezclar oficina y hotel).

    ``stream_status.json`` es el de la instancia principal (local 1); los
    procesos multi-local nuevos escriben ``stream_status_viavalentia.json``
    (o ``stream_status_<local>.json`` si se usa el id). Se elige el primer
    fichero que exista para el local y se conserva ``stream_status.json`` como
    fallback por compatibilidad con instalaciones de un solo local.
    """
    logs = os.path.join(ruta, "motor", "logs")
    lid = str(local_id or "1")
    candidatos = []
    if lid != "1":
        candidatos += [os.path.join(logs, f"stream_status_{lid}.json")]
        if lid == "3":
            candidatos.append(os.path.join(logs, "stream_status_viavalentia.json"))
    candidatos.append(os.path.join(logs, "stream_status.json"))
    for path in candidatos:
        if os.path.exists(path):
            return path
    return candidatos[0]


def cargar_status(ruta: str, local_id: str = "1") -> dict:
    """Estado del runner (``{}`` si no existe o está corrupto)."""
    path = _status_path(ruta, local_id)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def cargar_ledger(ruta: str, local_id: str, *, since=None, until=None,
                  generation: str | None = None,
                  camera: str | None = None) -> list[dict]:
    """Registros del ledger de publicaciones (ignora líneas corruptas).

    `since`/`until` aceptan lo que entiende `motor.audit.ventana.py` (epoch
    numérico, `-6h`, ISO, `hoy`...). Sin filtros se conserva todo (compatible).
    """
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    path = os.path.join(ruta, "motor", "stream_published", f"{local_id}.jsonl")
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if not _v.coincide_generacion(rec, generation):
                    continue
                if not _v.coincide_camara(rec, camera):
                    continue
                if not _v.en_ventana(_v.ts_de(rec, "ts", "captured_at",
                                              "frame_ts"), t0, t1):
                    continue
                out.append(rec)
    except OSError:
        pass
    return out


def cargar_sidecars(ruta: str, local_id: str, *, since=None, until=None,
                    generation: str | None = None,
                    camera: str | None = None) -> list[dict]:
    """Sidecars de clip de la instancia, con la cámara normalizada a texto."""
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    patron = os.path.join(ruta, "motor", "stream_clips", str(local_id), "*", "*.json")
    out: list[dict] = []
    for path in glob.glob(patron):
        try:
            with open(path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        cam = meta.get("camera_id")
        if cam is None:
            cam = os.path.basename(os.path.dirname(path))
        meta = dict(meta)
        meta["_camera"] = str(cam)
        meta["_path"] = path
        if not _v.coincide_generacion(meta, generation):
            continue
        if not _v.coincide_camara(meta, camera):
            continue
        if not _v.en_ventana(_v.ts_de(meta, "created", "ts", "frame_ts",
                                      "started_at"), t0, t1):
            continue
        out.append(meta)
    return out


# ---------------------------------------------------------------------------
# Construcción del embudo (función pura sobre las tres fuentes)
# ---------------------------------------------------------------------------


def _camara_vacia() -> dict:
    return {
        "eventos_movimiento": 0,
        "eventos_con_cara": 0,
        "caras_decididas": 0,
        "acciones": {a: 0 for a in ACCIONES},
        "motivos": {},
        "eventos_publicados": set(),
    }


_PAT_EXPIRADO = ("ttl", "expir", "caduc", "stale", "timeout", "max_age")
_PAT_TRANSFERIDO = ("transfer", "handoff", "retro")
_PAT_RECUPERADO = ("recover", "recuper", "rescue", "rescate")
_CAUSAS_PERDIDA = {
    "caducidad_administrativa": ("ttl", "expir", "caduc", "stale", "timeout",
                                 "max_age"),
    "sustitucion_valida": ("best_photo", "supersed", "replaced", "mejor_foto",
                           "update"),
    "material_inexistente": ("no_frame", "missing", "no_material",
                             "decode_error", "sin_frame", "missing_frame"),
    "saturacion_temporal": ("full", "shed", "overload", "stale_queue"),
    "presupuesto_agotado": ("budget", "governor", "rate_limit", "throttl",
                            "presupuesto"),
    "fallo_consumidor": ("consumer", "sink_error", "publish_fail", "error",
                         "exception"),
    "trabajo_obsoleto_resuelto": ("duplicate", "already", "idempot",
                                  "obsolete", "ya_resuelto"),
}


def _status_en_ventana(status: dict, t0, t1) -> bool:
    """¿Los contadores acumulados del status caben en la ventana pedida?

    Los contadores de `status` son acumulados desde `started_at` hasta ahora.
    Si se pide una ventana que empieza después de `started_at` (o termina antes
    del snapshot), mezclarlos con el ledger filtrado sumaría periodos distintos.
    """
    if t0 is None and t1 is None:
        return True
    started = _v.ts_de(status, "started_at")
    if started is None:
        return False
    try:
        elapsed = float(status.get("elapsed_s") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    ended = started + max(0.0, elapsed)
    if t0 is not None and started < t0:
        return False
    if t1 is not None and ended > t1:
        return False
    return True


def clasificar_cohortes(ledger: list[dict], status: dict | None = None) -> dict:
    """Separa trabajo en curso / completado / descartado / expirado /
    transferido / recuperado sin mezclar generaciones o periodos."""
    out = {"en_curso": 0, "completado": 0, "descartado": 0, "expirado": 0,
           "transferido": 0, "recuperado": 0}
    for rec in ledger or []:
        verdict = str(rec.get("verdict") or "")
        reason = str(rec.get("reason") or "").lower()
        if verdict in VERDICTOS_PUBLICADOS:
            out["completado"] += 1
        elif verdict == "discard":
            out["descartado"] += 1
        if any(k in reason for k in _PAT_EXPIRADO):
            out["expirado"] += 1
        if any(k in reason for k in _PAT_TRANSFERIDO):
            out["transferido"] += 1
        if any(k in reason for k in _PAT_RECUPERADO):
            out["recuperado"] += 1
    try:
        cand = (status or {}).get("candidates") or {}
        out["en_curso"] = int(cand.get("pending") or cand.get("queued") or 0)
    except Exception:  # noqa: BLE001
        out["en_curso"] = 0
    return out


def clasificar_causas_perdida(ledger: list[dict], status: dict | None = None) -> dict:
    """Clasifica motivos de perdida/descartes por causa tecnica (V4.5 U05.01)."""
    out = {k: 0 for k in _CAUSAS_PERDIDA}
    out["perdida_definitiva"] = 0
    out["reinicio"] = 0
    # Orden de prioridad: causas mas especificas primero (p. ej. un
    # `decode_error` es material inexistente, no un fallo generico de consumidor).
    orden = [
        ("caducidad_administrativa", _CAUSAS_PERDIDA["caducidad_administrativa"]),
        ("sustitucion_valida", _CAUSAS_PERDIDA["sustitucion_valida"]),
        ("material_inexistente", _CAUSAS_PERDIDA["material_inexistente"]),
        ("trabajo_obsoleto_resuelto", _CAUSAS_PERDIDA["trabajo_obsoleto_resuelto"]),
        ("presupuesto_agotado", _CAUSAS_PERDIDA["presupuesto_agotado"]),
        ("saturacion_temporal", _CAUSAS_PERDIDA["saturacion_temporal"]),
        ("fallo_consumidor", _CAUSAS_PERDIDA["fallo_consumidor"]),
    ]
    for rec in ledger or []:
        verdict = str(rec.get("verdict") or "")
        reason = str(rec.get("reason") or "").lower()
        matched = False
        for causa, keys in orden:
            if any(k in reason for k in keys):
                out[causa] += 1
                matched = True
                break
        if verdict == "discard" and not matched:
            out["perdida_definitiva"] += 1
    try:
        st = status or {}
        out["reinicio"] = int(st.get("restarts")
                              or st.get("restart_count") or 0)
    except Exception:  # noqa: BLE001
        out["reinicio"] = 0
    return out


def construir_embudo(status: dict, ledger: list[dict], sidecars: list[dict],
                     local_id: str, *, generation: str | None = None,
                     since=None, until=None,
                     camera: str | None = None,
                     camaras_esperadas: list | None = None) -> dict:
    """Embudo por cámara + totales globales a partir de las tres fuentes.

    Devuelve un dict con ``global``, ``camaras`` (lista ordenada por cámara) y
    ``total``. Los conjuntos internos se convierten en conteos.

    Los filtros (`generation`, `since`, `until`, `camera`) permiten pedir una
    ventana coherente y evitan mezclar el ledger de varias generaciones/días.
    El `status` es un único instantáneo: si se pide otra generación, sus
    contadores no se usan.
    """
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    if generation and str(status.get("generation") or "") not in ("", str(generation)):
        status = {}
    # V4.4 U00.03: los contadores del status son acumulados desde started_at;
    # no se mezclan con una ventana/periodo distintos.
    status_en_ventana = _status_en_ventana(status, t0, t1)
    if not status_en_ventana:
        status = {}
    ledger = [r for r in (ledger or [])
              if _v.coincide_generacion(r, generation)
              and _v.coincide_camara(r, camera)
              and _v.en_ventana(_v.ts_de(r, "ts", "captured_at", "frame_ts"),
                                t0, t1)]
    sidecars = [m for m in (sidecars or [])
                if _v.coincide_generacion(m, generation)
                and _v.coincide_camara(m, camera)
                and _v.en_ventana(_v.ts_de(m, "created", "ts", "frame_ts",
                                            "started_at"), t0, t1)]
    cams: dict[str, dict] = {}

    def _cam(cid) -> dict:
        return cams.setdefault(str(cid), _camara_vacia())

    # 1) Eventos de movimiento y candidatos: estado del runner.
    quiere_cam = ({c.strip() for c in str(camera).split(",") if c.strip()}
                  if camera else set())
    for cam in status.get("cameras") or []:
        if not isinstance(cam, dict):
            continue
        cid = cam.get("camera_id")
        if cid is None:
            continue
        if quiere_cam and str(cid) not in quiere_cam:
            continue
        d = _cam(cid)
        try:
            d["eventos_movimiento"] += int(cam.get("events") or 0)
        except (TypeError, ValueError):
            pass

    # 2) Eventos con cara y eventos observados: sidecars de clip.
    eventos_sidecar: dict[str, set[str]] = collections.defaultdict(set)
    eventos_face: dict[str, set[str]] = collections.defaultdict(set)
    for meta in sidecars:
        cid = str(meta.get("_camera") or meta.get("camera_id") or "")
        if not cid:
            continue
        ev = str(meta.get("event_id") or "")
        if not ev:
            continue
        eventos_sidecar[cid].add(ev)
        if "face" in (meta.get("reasons") or []):
            eventos_face[cid].add(ev)
    for cid, evs in eventos_sidecar.items():
        d = _cam(cid)
        # Si el status no reporta eventos de esta cámara, el sidecar es la
        # mejor cota inferior de eventos de movimiento.
        if d["eventos_movimiento"] == 0:
            d["eventos_movimiento"] = len(evs)
        d["eventos_con_cara"] = len(eventos_face.get(cid, ()))

    # 3) Decisiones y publicaciones: ledger.
    for rec in ledger:
        cid = str(rec.get("camera_id") or "")
        if not cid:
            continue
        d = _cam(cid)
        d["caras_decididas"] += 1
        verdict = str(rec.get("verdict") or "")
        if verdict in d["acciones"]:
            d["acciones"][verdict] += 1
        reason = str(rec.get("reason") or "")
        clave = f"{verdict}:{reason}" if reason else verdict
        d["motivos"][clave] = d["motivos"].get(clave, 0) + 1
        ev = str(rec.get("event_id") or "")
        if verdict in VERDICTOS_PUBLICADOS and ev:
            d["eventos_publicados"].add(ev)

    # Cámaras esperadas sin ninguna fuente: se muestran en ceros para no
    # ocultar las cámaras donde el sistema no detectó ningún evento.
    cams_fuente = set(cams)
    esperadas = []
    if camaras_esperadas:
        for c in camaras_esperadas:
            s = str(c).strip()
            if not s:
                continue
            # Acepta "local:cam" o "cam" (se compara por camera_id).
            cam = s.split(":")[-1] if ":" in s else s
            if cam not in esperadas:
                esperadas.append(cam)
            if cam not in cams:
                _cam(cam)

    # Cierre: publicados y recall.
    filas = []
    total = _camara_vacia()
    for cid in sorted(cams, key=lambda c: (len(c), c)):
        d = cams[cid]
        publicados = len(d["eventos_publicados"])
        recall = (round(publicados / d["eventos_con_cara"], 3)
                  if d["eventos_con_cara"] else None)
        sin_det = (int(d["eventos_movimiento"]) == 0 and
                   int(d["eventos_con_cara"]) == 0 and
                   int(d["caras_decididas"]) == 0)
        fila = {
            "camera_id": cid,
            "eventos_movimiento": int(d["eventos_movimiento"]),
            "eventos_con_cara": int(d["eventos_con_cara"]),
            "caras_decididas": int(d["caras_decididas"]),
            "acciones": dict(d["acciones"]),
            "motivos": dict(sorted(d["motivos"].items())),
            "eventos_publicados": publicados,
            "recall_publicado": recall,
            "sin_detecciones": sin_det,
        }
        filas.append(fila)
        total["eventos_movimiento"] += fila["eventos_movimiento"]
        total["eventos_con_cara"] += fila["eventos_con_cara"]
        total["caras_decididas"] += fila["caras_decididas"]
        for a in ACCIONES:
            total["acciones"][a] += fila["acciones"][a]
        for k, v in fila["motivos"].items():
            total["motivos"][k] = total["motivos"].get(k, 0) + v
        total["eventos_publicados"].update(d["eventos_publicados"])

    publicados_total = len(total["eventos_publicados"])
    total_fila = {
        "eventos_movimiento": total["eventos_movimiento"],
        "eventos_con_cara": total["eventos_con_cara"],
        "caras_decididas": total["caras_decididas"],
        "acciones": total["acciones"],
        "motivos": dict(sorted(total["motivos"].items())),
        "eventos_publicados": publicados_total,
        "recall_publicado": (round(publicados_total / total["eventos_con_cara"], 3)
                             if total["eventos_con_cara"] else None),
    }

    # Global: estado del runner (contadores no desglosados por cámara).
    inferencia = status.get("inference") or {}
    identidad = (inferencia.get("identity") or {}) if isinstance(inferencia, dict) else {}
    glob = {
        "local_id": str(local_id),
        "modo": status.get("mode"),
        "generacion": status.get("generation") or generation,
        "elapsed_s": status.get("elapsed_s"),
        "candidatos": dict(status.get("candidates") or {}),
        "eventos": dict(status.get("events") or {}),
        "caras_detectadas": inferencia.get("faces"),
        "decisiones": {
            "match": inferencia.get("matches"),
            "provisional": inferencia.get("provisional"),
            "reinforce": inferencia.get("reinforced"),
            "defer": inferencia.get("deferred"),
            "discard": inferencia.get("discarded"),
        },
        "defer_reasons": dict(identidad.get("defer_reasons") or {}),
        "discard_reasons": dict(identidad.get("discard_reasons") or {}),
    }
    sin_detecciones = [f["camera_id"] for f in filas if f["sin_detecciones"]]
    ausentes = [c for c in esperadas if c not in cams_fuente]
    cobertura_camaras = {
        "esperadas": len(esperadas),
        "presentes": len(filas),
        "ausentes": ausentes,
        "sin_detecciones": sin_detecciones,
    }
    return {"global": glob, "camaras": filas, "total": total_fila,
            "camaras_esperadas": esperadas,
            "cobertura_camaras": cobertura_camaras,
            "status_en_ventana": bool(status_en_ventana),
            "cohortes": clasificar_cohortes(ledger, status),
            "causas_perdida": clasificar_causas_perdida(ledger, status)}


# ---------------------------------------------------------------------------
# Presentación
# ---------------------------------------------------------------------------


def _tabla(cabeceras: list[str], filas: list[list]) -> str:
    """Tabla de texto con anchos calculados (sin dependencias)."""
    celdas = [[str(c) for c in cabeceras]]
    celdas += [[("—" if v is None else str(v)) for v in fila] for fila in filas]
    anchos = [max(len(fila[i]) for fila in celdas) for i in range(len(cabeceras))]
    lineas = []
    for i, fila in enumerate(celdas):
        lineas.append("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            lineas.append("  ".join("-" * a for a in anchos))
    return "\n".join(lineas)


def imprimir(rep: dict) -> None:
    """Imprime el embudo legible: cabecera global + tabla por cámara + motivos."""
    g = rep.get("global") or {}
    t = rep.get("total") or {}
    print(f"== Embudo del stream — local {g.get('local_id')} ==")
    print(f"modo={g.get('modo')}  generación={g.get('generacion')}  "
          f"transcurrido={g.get('elapsed_s')} s")
    ev = g.get("eventos") or {}
    cand = g.get("candidatos") or {}
    print(f"eventos de movimiento (status): {ev.get('total')} · "
          f"con evidencia: {ev.get('kept_evidence')}")
    print(f"candidatos: aceptados={cand.get('accepted')} "
          f"duplicados={cand.get('duplicates')} llenos={cand.get('full')} "
          f"shed(backpressure)={cand.get('shed')}")
    print(f"caras detectadas: {g.get('caras_detectadas')}")
    dec = g.get("decisiones") or {}
    print("decisiones globales: " + " · ".join(
        f"{k}={v}" for k, v in dec.items()))
    if g.get("defer_reasons"):
        print(f"  motivos de defer: {g['defer_reasons']}")
    if g.get("discard_reasons"):
        print(f"  motivos de discard: {g['discard_reasons']}")
    print()
    print("Por cámara (defer/discard solo si el ledger los registra; "
          "los totales reales están arriba):")
    filas = []
    for c in rep.get("camaras") or []:
        acc = c.get("acciones") or {}
        filas.append([
            c["camera_id"], c["eventos_movimiento"], c["eventos_con_cara"],
            c["caras_decididas"], acc.get("match", 0), acc.get("provisional", 0),
            acc.get("reinforce", 0), acc.get("defer", 0), acc.get("discard", 0),
            c["eventos_publicados"], c["recall_publicado"],
        ])
    acc = t.get("acciones") or {}
    filas.append([
        "TOTAL", t.get("eventos_movimiento"), t.get("eventos_con_cara"),
        t.get("caras_decididas"), acc.get("match", 0), acc.get("provisional", 0),
        acc.get("reinforce", 0), acc.get("defer", 0), acc.get("discard", 0),
        t.get("eventos_publicados"), t.get("recall_publicado"),
    ])
    print(_tabla(
        ["Cámara", "eventos", "con_cara", "caras", "match", "prov", "refor",
         "defer", "discard", "publicados", "recall"],
        filas))
    motivos = [(c["camera_id"], c.get("motivos") or {}) for c in
               (rep.get("camaras") or []) if c.get("motivos")]
    if motivos:
        print("\nMotivos por cámara:")
        for cid, m in motivos:
            detalle = ", ".join(f"{k}={v}" for k, v in m.items())
            print(f"  cam {cid}: {detalle}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto (default '.')")
    ap.add_argument("--local-id", default="1", help="instancia local (default 1)")
    ap.add_argument("--since", default=None,
                    help="inicio de la ventana (ISO, epoch, -6h, hoy)")
    ap.add_argument("--until", default=None,
                    help="fin de la ventana (ISO, epoch; vacío = ahora)")
    ap.add_argument("--generation", default=None,
                    help="filtra ledger/clips por generación del runner")
    ap.add_argument("--camera", default=None,
                    help="filtra por cámara (una o varias separadas por coma)")
    ap.add_argument("--status-file", default=None,
                    help="fichero de estado del runner (por defecto se elige por local)")
    ap.add_argument("--camaras-esperadas", default=None,
                    help="ej. '1:14,15;3:35,36' (cámaras sin eventos salen en ceros)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(_normalizar_since(argv))

    if args.status_file:
        try:
            with open(args.status_file, encoding="utf-8") as fh:
                status = json.load(fh)
            if not isinstance(status, dict):
                status = {}
        except (OSError, json.JSONDecodeError):
            status = {}
    else:
        status = cargar_status(args.ruta, args.local_id)
    ledger = cargar_ledger(args.ruta, args.local_id, since=args.since,
                           until=args.until, generation=args.generation,
                           camera=args.camera)
    sidecars = cargar_sidecars(args.ruta, args.local_id, since=args.since,
                               until=args.until, generation=args.generation,
                               camera=args.camera)
    rep = construir_embudo(status, ledger, sidecars, args.local_id,
                           generation=args.generation, since=args.since,
                           until=args.until, camera=args.camera,
                           camaras_esperadas=_parse_camaras_esperadas(
                               args.camaras_esperadas))
    rep["ventana"] = {
        "since": _v.parse_instante(args.since),
        "until": _v.parse_instante(args.until),
        "generation": args.generation,
        "camera": args.camera,
    }
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        if not status and not ledger and not sidecars:
            print("aviso: no se encontraron fuentes (status/ledger/sidecars) "
                  f"bajo {os.path.abspath(args.ruta)}", file=sys.stderr)
        imprimir(rep)
    return 0


def _normalizar_since(argv: list[str] | None) -> list[str]:
    """Convierte `--since -6h` en `--since=-6h` (argparse lo toma por opción)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(args[:-1]):
        if arg not in ("--since", "--until"):
            continue
        valor = args[i + 1]
        if valor.startswith("-") and not _es_numero(valor):
            args[i] = arg + "=" + valor
            del args[i + 1]
            break
    return args


def _es_numero(texto: str) -> bool:
    """Epoch negativo (`-100`) no es una opción; `-6h` sí lo parece."""
    try:
        float(texto)
        return True
    except ValueError:
        return False


def _parse_camaras_esperadas(raw) -> list:
    """Parsea '1:14,15;3:35,36' (o lista) a ids de cámara sin duplicados."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(c).split(":")[-1] for c in raw if str(c).strip()]
    out: list[str] = []
    for bloque in str(raw).split(";"):
        for token in bloque.split(","):
            t = token.strip()
            if not t:
                continue
            cam = t.split(":")[-1] if ":" in t else t
            if cam and cam not in out:
                out.append(cam)
    return out


if __name__ == "__main__":
    sys.exit(main())
