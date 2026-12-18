#!/usr/bin/env python3
"""Conciliación de trazabilidad extremo a extremo (V4/S02) — solo lectura.

Toma el ``stream_status*.json`` de cada local (y opcionalmente más de un
fichero por ``--status-file``) y separa, sin exponer datos biométricos:

- liberación administrativa (stale, out_of_order, missing_frame, shadow,
  rejected, unknown) frente a inferencia real (``detector_ok_faces`` /
  ``detector_ok_empty``, M2);
- detección (caras devueltas por el detector) y errores
  (decode_error, detector_error, fallo posterior);
- conservación (evidencia conservada/publicada) y clasificación
  (match/provisional/reinforce, con defer/discard aparte);
- cohortes de eventos por cámara/generación: abiertos, con candidato, con
  inferencia real, pérdidos sin inferencia, pendientes de recuperación y sin
  resolver.

Los campos nuevos sólo existen en motores con ``metrics_version >= 2``; si
faltan se devuelve ``None`` y se listan en ``missing_fields`` (nunca 0
inventado). No lee imágenes, streams, BD ni escribe en producción.

Uso:
    python3 -m motor.audit.trace_e2e --ruta .
    python3 -m motor.audit.trace_e2e --status-file 1=motor/logs/stream_status.json \\
        --status-file 3=motor/logs/stream_status_viavalentia.json --json
    python3 -m motor.audit.capture_baseline --ruta . --intervalo 10 \\
        --iteraciones 6 --salida-json /tmp/opencode/s02-base.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from motor.core import capture_metrics as cm

SCHEMA_VERSION = 2
CONSERVATION_PREFIX = "inference.publication.evidence."


def _int(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _ratio(num, den):
    if num is None or den is None or den <= 0:
        return None
    return round(float(num) / float(den), 4)


def _counters_from_status(status: dict) -> dict[str, int]:
    """Contadores aplanados compatibles con el motor v2."""
    if not isinstance(status, dict):
        return {}
    snap = cm.normalizar_snapshot(status, "1")
    return dict(snap.get("contadores") or {})


def conciliar_status(status: dict, local_id: str = "1") -> dict:
    """Devuelve el bloque de conciliación M1/M2 de un local."""
    missing: list[str] = []
    if not isinstance(status, dict) or not status:
        return {
            "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
            "presente": False, "generacion": None, "metrics_version": None,
            "intentos": None, "separaciones": None, "eventos": None,
            "conservacion": None, "clasificacion": None,
            "errores": None, "missing_fields": ["status"],
            "privacy": "solo_agregados",
        }
    ct = _counters_from_status(status)
    inf = status.get("inference") if isinstance(status.get("inference"),
                                                 dict) else {}
    broker = status.get("broker") if isinstance(status.get("broker"),
                                                dict) else {}
    att = inf.get("attempts") if isinstance(inf.get("attempts"), dict) else None
    counters = (att.get("counters")
                if isinstance(att, dict) and isinstance(att.get("counters"), dict)
                else None)

    def att_counter(name):
        if counters is None:
            return None
        return _int(counters.get(name))

    real_total = _int(att.get("inferences_real")) if att else None
    attempts_total = _int(att.get("total")) if att else None
    post_failure = _int(att.get("post_failure")) if att else None
    detector_ok = _int(att.get("detector_ok")) if att else None
    if att is None:
        missing.append("attempts")
    else:
        for k, v in (("total", attempts_total),
                     ("inferences_real", real_total),
                     ("post_failure", post_failure)):
            if v is None:
                missing.append(f"attempts.{k}")

    admin_keys = ("stale", "out_of_order", "missing_frame", "shadow",
                  "rejected")
    liberacion = None
    errores_etapa = None
    ok_faces = att_counter("detector_ok_faces")
    ok_empty = att_counter("detector_ok_empty")
    if counters is not None:
        liberacion = {k: att_counter(k) for k in admin_keys}
        errores_etapa = {
            "decode_error": att_counter("decode_error"),
            "detector_error": att_counter("detector_error"),
            "post_failure": post_failure,
        }
        lib_sum = None
        if all(v is not None for v in liberacion.values()):
            lib_sum = sum(liberacion.values())
        ok_sum = None
        if ok_faces is not None and ok_empty is not None:
            ok_sum = ok_faces + ok_empty
        counters_sum = None
        if all(v is not None for v in counters.values()):
            counters_sum = sum(int(v) for v in counters.values())
        cuadra = None
        if attempts_total is not None and counters_sum is not None:
            cuadra = {
                "suma_counters_igual_total": counters_sum == attempts_total,
                "inferencia_real_igual_ok": (
                    None if (real_total is None or ok_sum is None)
                    else real_total == ok_sum),
            }
        separaciones = {
            "inferencia_real": real_total,
            "detector_ok_faces": ok_faces,
            "detector_ok_empty": ok_empty,
            "detector_ok_total": detector_ok,
            "liberacion_administrativa": lib_sum,
            "detalle_liberacion": liberacion,
            "errores_etapa": errores_etapa,
            "unknown": att_counter("unknown"),
            "cuadra": cuadra,
        }
    else:
        separaciones = None
        missing.append("attempts.counters")

    # Cohorte de eventos (M1/M2): abiertos (cámara) -> candidato -> real.
    opened = _int((status.get("events") or {}).get("total"))
    kept = _int((status.get("events") or {}).get("kept_evidence"))
    created = _int(broker.get("events_created"))
    con_real = _int(broker.get("events_processed"))
    perdidos = _int(broker.get("events_lost"))
    pendientes = _int(broker.get("events_pending_recovery"))
    sin_resolver = _int(broker.get("events_unresolved"))
    eventos = {
        "abiertos": opened,
        "con_evidencia_conservada": kept,
        "con_candidato": created,
        "con_inferencia_real": con_real,
        "sin_inferencia": perdidos,
        "pendientes_recuperacion": pendientes,
        "sin_resolver": sin_resolver,
        "sin_candidato": (None if opened is None or created is None
                          else max(0, opened - created)),
        "ratio_con_inferencia_real": _ratio(con_real, created),
        "primer_candidato_creado": _int(broker.get("first_candidate_created")),
        "primer_candidato_procesado": _int(
            broker.get("first_candidate_processed")),
        "primer_candidato_caducado_bruto": _int(
            broker.get("first_candidate_expired")),
        "primer_candidato_no_procesado": _int(
            broker.get("first_candidate_not_processed")),
        "primer_candidato_diferido": _int(
            broker.get("first_candidate_deferred")),
        "perdida_primera_oportunidad": _ratio(
            _int(broker.get("first_candidate_not_processed")),
            _int(broker.get("first_candidate_created"))),
        "caducidad_bruta": _ratio(
            _int(broker.get("first_candidate_expired")),
            _int(broker.get("first_candidate_created"))),
    }
    for k in ("con_candidato", "con_inferencia_real", "sin_inferencia"):
        if eventos[k] is None:
            missing.append(f"eventos.{k}")

    # Conservación y clasificación (separadas de la inferencia real).
    pub = inf.get("publication") if isinstance(inf.get("publication"), dict) else None
    evid = None
    if pub is not None:
        ev = pub.get("evidence") if isinstance(pub.get("evidence"), dict) else {}
        evid = {
            "publicacion_aplicada": _int(pub.get("applied")),
            "publicacion_duplicados": _int(pub.get("duplicates")),
            "publicacion_errores": _int(pub.get("errors")),
            "evidencia": {str(k): _int(v) for k, v in sorted(ev.items())},
        }
    else:
        missing.append("inference.publication")
    conservacion = {
        "eventos_con_evidencia": kept,
        "estados_evidencia": (dict(inf.get("evidence_states") or {})
                              if isinstance(inf.get("evidence_states"), dict)
                              else None),
        "conservacion": (dict(inf.get("evidence_conservation") or {})
                         if isinstance(inf.get("evidence_conservation"), dict)
                         else None),
        "publicacion": evid,
    }
    matches = _int(inf.get("matches"))
    provisional = _int(inf.get("provisional"))
    reinforced = _int(inf.get("reinforced"))
    deferred = _int(inf.get("deferred"))
    discarded = _int(inf.get("discarded"))
    capturas = (None if None in (matches, provisional, reinforced)
                else matches + provisional + reinforced)
    clasificacion = {
        "match": matches, "provisional": provisional,
        "reinforced": reinforced, "capturas_clasificadas": capturas,
        "deferred": deferred, "discarded": discarded,
        "caras_detectadas": _int(inf.get("faces")),
        "caras_conservadas": (None if _int(inf.get("faces")) is None
                              or discarded is None
                              else max(0, _int(inf.get("faces")) - discarded)),
    }
    errores = {
        "worker_errors": _int(inf.get("errors")),
        "stale_skipped": _int(inf.get("stale_skipped")),
        "out_of_order": _int(inf.get("out_of_order")),
        "publish_skipped_stale": _int(inf.get("publish_skipped_stale")),
        "post_failure": post_failure,
    }
    return {
        "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
        "presente": True,
        "generacion": status.get("generation"),
        "modo": status.get("mode"),
        "instancia": status.get("instance"),
        "ts": _num(status.get("ts")),
        "metrics_version": _int(inf.get("metrics_version")),
        "intentos": {
            "total": attempts_total,
            "por_resultado": ({str(k): _int(v)
                               for k, v in sorted(counters.items())}
                              if counters is not None else None),
            "timings_monotonic_s": (att.get("timings_monotonic_s")
                                    if isinstance(att, dict) else None),
            "clock_domains": (att.get("clock_domains")
                              if isinstance(att, dict) else None),
        } if att is not None else None,
        "separaciones": separaciones,
        "eventos": eventos,
        "conservacion": conservacion,
        "clasificacion": clasificacion,
        "errores": errores,
        "missing_fields": sorted(set(missing)),
        "privacy": "solo_agregados",
    }


def conciliar_locales(estados: dict[str, dict], *, ahora: float | None = None,
                      fresh_max_s: float = 60.0) -> dict:
    """Concilia todos los locales y muestra frescura y 42 cámaras."""
    ahora = time.time() if ahora is None else float(ahora)
    locales = {}
    total_cams = presentes = con_frames = 0
    for local in sorted(estados, key=lambda x: (len(str(x)), str(x))):
        st = estados[local] or {}
        bloque = conciliar_status(st, local)
        cams = st.get("cameras") if isinstance(st.get("cameras"), list) else []
        presentes += len(cams)
        total_cams += len(cams)
        for c in cams:
            fa = _num((c or {}).get("frame_age_s")) if isinstance(c, dict) else None
            if fa is not None and fa <= fresh_max_s:
                con_frames += 1
        ts = _num(st.get("ts"))
        bloque["frescura_s"] = None if ts is None else round(
            max(0.0, ahora - ts), 3)
        locales[local] = bloque
    return {
        "schema_version": SCHEMA_VERSION,
        "generado_ts": ahora,
        "generado_en": cm._iso(ahora),
        "locales": locales,
        "resumen": {
            "locales_presentes": sum(1 for b in locales.values()
                                     if b.get("presente")),
            "camaras_presentes": presentes,
            "camaras_con_frames": con_frames,
        },
        "privacy": "solo_agregados",
    }


def formatear(res: dict) -> str:
    lineas = [
        f"== Trazabilidad extremo a extremo V4/S02 — {res.get('generado_en')} ==",
        (f"locales={res['resumen']['locales_presentes']} · "
         f"cámaras={res['resumen']['camaras_presentes']} · "
         f"con_frames={res['resumen']['camaras_con_frames']}"),
    ]
    for local, b in (res.get("locales") or {}).items():
        lineas.append("")
        lineas.append(f"--- Local {local} (modo={b.get('modo')} gen={b.get('generacion')} "
                      f"metrics_version={b.get('metrics_version')}) ---")
        if not b.get("presente"):
            lineas.append("sin datos")
            continue
        ev = b.get("eventos") or {}
        lineas.append(
            "eventos: abiertos={abiertos} con_candidato={con_candidato} "
            "con_inferencia_real={con_inferencia_real} "
            "sin_inferencia={sin_inferencia} "
            "pendientes={pendientes_recuperacion} sin_resolver={sin_resolver} "
            "sin_candidato={sin_candidato} ratio_real={ratio_con_inferencia_real}".format(**ev))
        sep = b.get("separaciones") or {}
        lineas.append(
            "intentos: real={inferencia_real} ok_caras={detector_ok_faces} "
            "ok_vacio={detector_ok_empty} liberacion_admin={liberacion_administrativa} "
            "fallo_posterior={post}".format(
                post=(sep.get("errores_etapa") or {}).get("post_failure"),
                **sep))
        cls = b.get("clasificacion") or {}
        lineas.append(
            "clasificación: match={match} provisional={provisional} "
            "reinforce={reinforced} capturas={capturas_clasificadas} "
            "defer={deferred} discard={discarded} caras={caras_detectadas}".format(**cls))
        if b.get("missing_fields"):
            lineas.append("missing: " + ", ".join(b["missing_fields"]))
    return "\n".join(lineas) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto")
    ap.add_argument("--locales", default=None,
                    help="locales separados por coma")
    ap.add_argument("--status-file", action="append", default=[],
                    help="LOCAL=RUTA del estado (repetible)")
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--fresh-max-s", type=float, default=60.0)
    ap.add_argument("--salida-json", default=None)
    ap.add_argument("--salida-md", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    locales = ([x.strip() for x in args.locales.split(",") if x.strip()]
               if args.locales else None)
    status_files = {}
    for item in args.status_file:
        if "=" in item:
            local, path = item.split("=", 1)
            status_files[local.strip()] = path.strip()
    estados_raw = cm.cargar_estados(
        args.ruta, locales=locales, status_files=status_files or None)
    estados = {k: (v or {}).get("status") or {} for k, v in estados_raw.items()}
    res = conciliar_locales(estados, ahora=args.now,
                            fresh_max_s=args.fresh_max_s)
    if args.salida_json:
        cm.escribir_json(args.salida_json, res)
    if args.salida_md:
        tmp = args.salida_md + ".tmp"
        os.makedirs(os.path.dirname(os.path.abspath(args.salida_md)),
                    exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(formatear(res))
        os.replace(tmp, args.salida_md)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1, sort_keys=True))
    else:
        print(formatear(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
