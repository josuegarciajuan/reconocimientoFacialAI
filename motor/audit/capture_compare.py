#!/usr/bin/env python3
"""Compara dos informes de captura facial V3 (antes/después) — F0.

Lee dos informes JSON generados por ``motor.audit.capture_baseline`` (o
``motor.core.capture_metrics``), calcula deltas por métrica (global y por
establecimiento) y por cámara, y muestra una tabla legible con el delta
absoluto y porcentual. Solo lectura; tolerante a informes parciales.

Uso:
    python3 -m motor.audit.capture_compare --antes base.json --despues v3.json
    python3 -m motor.audit.capture_compare --antes base.json --despues v3.json --json
"""
from __future__ import annotations

import argparse
import json
import sys

from motor.core.capture_metrics import METRICAS_CLAVE

#: Dirección deseada de cada métrica (informativa; no bloquea).
DIRECCION = {
    "eventos_abiertos": "subir",
    "eventos_con_evidencia": "subir",
    "candidatos_generados": "subir",
    "candidatos_reemplazados": "estable",
    "candidatos_caducados": "bajar",
    "candidatos_descartados": "bajar",
    "inferencias": "estable",
    "caras_detectadas": "subir",
    "caras_conservadas": "subir",
    "caras_pequenas_bloqueadas": "bajar",
    "fotografias_clasificables": "subir",
    "hq_queued": "subir",
    "hq_faces": "subir",
    "rescue_queued": "estable",
    "rescue_matched": "subir",
    "encodings_admitidos": "subir",
    "cruces": "subir",
    "cruces_guardados": "subir",
}

#: Medidores por cámara que se comparan (dirección: subir/bajar).
MEDIDORES_CAMARA = {
    "fps_procesado_60s": "subir",
    "fps_decodificado_60s": "subir",
    "edad_frame_s": "bajar",
}

CONTADORES_CAMARA = (
    "frames", "events", "crossings", "reconnects", "capture_dropped",
    "capture.decoded_total", "capture.delivered_total",
    "capture.replaced_total", "capture.decode_errors",
    "capture.reconnect_count",
)


def cargar_informe(path: str) -> dict:
    """Carga un informe JSON (``{}`` si no existe o no es un objeto)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _num(valor):
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    return None


def _delta(antes, despues) -> dict:
    a = _num(antes)
    b = _num(despues)
    if a is None or b is None:
        return {"antes": a, "despues": b, "delta": None, "delta_pct": None}
    delta = b - a
    pct = round(delta / a * 100.0, 2) if a != 0 else None
    return {"antes": a, "despues": b, "delta": round(delta, 4),
            "delta_pct": pct}


def _metricas_locales(informe: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for local, est in (informe.get("establecimientos") or {}).items():
        metricas = dict(est.get("metricas") or {})
        # Fallback: recalcular desde contadores si el informe es antiguo.
        if not metricas and est.get("contadores"):
            from motor.core.capture_metrics import resumen_metricas
            metricas = resumen_metricas(est["contadores"])
        elapsed = _num(est.get("transcurrido_s"))
        out[str(local)] = {
            "metricas": metricas,
            "transcurrido_s": elapsed,
            "camaras": est.get("camaras") or {},
            "motivos": est.get("motivos_rechazo") or {},
            "salud": est.get("salud") or {},
            "nombre": est.get("nombre") or "",
        }
    return out


def _metricas_globales(informe: dict, locales: dict[str, dict]) -> dict:
    res = (informe.get("resumen") or {}).get("metricas")
    if isinstance(res, dict) and res:
        return dict(res)
    out: dict[str, float] = {}
    for datos in locales.values():
        for k, v in (datos.get("metricas") or {}).items():
            if isinstance(v, (int, float)):
                out[k] = out.get(k, 0) + v
    return out


def _tasa_hora(valor, elapsed_s):
    v = _num(valor)
    e = _num(elapsed_s)
    if v is None or not e or e <= 0:
        return None
    return round(v / (e / 3600.0), 2)


def _metrics_version(informe: dict):
    """Versión de esquema de métricas visible en el informe (o None)."""
    if not isinstance(informe, dict):
        return None
    res = informe.get("resumen")
    if isinstance(res, dict):
        m = res.get("metricas")
        if isinstance(m, dict) and m.get("metrics_version") is not None:
            return m.get("metrics_version")
        if res.get("metrics_version") is not None:
            return res.get("metrics_version")
    for local in (informe.get("establecimientos") or {}).values():
        if not isinstance(local, dict):
            continue
        m = local.get("metricas") or {}
        if isinstance(m, dict) and m.get("metrics_version") is not None:
            return m.get("metrics_version")
        if local.get("metrics_version") is not None:
            return local.get("metrics_version")
    return None


def _comparar_metricas(antes_m: dict, despues_m: dict, *,
                       elapsed_antes=None, elapsed_despues=None) -> dict:
    claves = list(METRICAS_CLAVE.keys())
    for d in (antes_m or {}, despues_m or {}):
        for k in d:
            if k not in claves:
                claves.append(k)
    out: dict[str, dict] = {}
    for clave in claves:
        a = (antes_m or {}).get(clave)
        b = (despues_m or {}).get(clave)
        if a is None and b is None:
            continue
        fila = _delta(a, b)
        fila["direccion"] = DIRECCION.get(clave)
        fila["antes_hora"] = _tasa_hora(a, elapsed_antes)
        fila["despues_hora"] = _tasa_hora(b, elapsed_despues)
        out[clave] = fila
    return out


def _comparar_camaras(antes_cams: dict, despues_cams: dict) -> dict:
    salida: dict[str, dict] = {}
    for cid in sorted(set(antes_cams or {}) | set(despues_cams or {}),
                      key=lambda c: (len(c), c)):
        a = (antes_cams or {}).get(cid) or {}
        b = (despues_cams or {}).get(cid) or {}
        ac = a.get("contadores") or {}
        bc = b.get("contadores") or {}
        am = a.get("medidores") or {}
        bm = b.get("medidores") or {}
        contadores = {}
        for clave in CONTADORES_CAMARA:
            va = ac.get(clave)
            vb = bc.get(clave)
            # Claves anidadas capture.* se guardan con punto en contadores.
            if va is None and vb is None:
                continue
            contadores[clave] = _delta(va, vb)
        medidores = {}
        for clave in MEDIDORES_CAMARA:
            va = am.get(clave) if clave in am else None
            vb = bm.get(clave) if clave in bm else None
            if va is None and vb is None:
                continue
            fila = _delta(va, vb)
            fila["direccion"] = MEDIDORES_CAMARA[clave]
            medidores[clave] = fila
        salida[str(cid)] = {
            "presente_antes": bool(a.get("presente")),
            "presente_despues": bool(b.get("presente")),
            "estado_antes": a.get("estado"),
            "estado_despues": b.get("estado"),
            "contadores": contadores,
            "medidores": medidores,
        }
    return salida


def comparar(antes: dict, despues: dict) -> dict:
    """Compara dos informes y devuelve deltas globales, por local y cámara."""
    la = _metricas_locales(antes)
    lb = _metricas_locales(despues)
    ga = _metricas_globales(antes, la)
    gb = _metricas_globales(despues, lb)
    # Tiempo total observado (suma de transcurridos por local si existe).
    ea = sum(d["transcurrido_s"] for d in la.values()
             if isinstance(d.get("transcurrido_s"), (int, float))) or None
    eb = sum(d["transcurrido_s"] for d in lb.values()
             if isinstance(d.get("transcurrido_s"), (int, float))) or None
    va = _metrics_version(antes)
    vb = _metrics_version(despues)
    advertencias = []
    if va is not None and vb is not None and va != vb:
        advertencias.append(
            f"metrics_version distinta ({va} vs {vb}): los contadores pueden "
            "no ser directamente comparables")
    salida = {
        "version": 1,
        "metrics_version_antes": va,
        "metrics_version_despues": vb,
        "compatible_esquema": (va == vb) if (va is not None and vb is not None)
        else None,
        "advertencias": advertencias,
        "antes": {
            "generado_en": antes.get("generado_en"),
            "ts": antes.get("ts"),
            "locales": sorted(la),
        },
        "despues": {
            "generado_en": despues.get("generado_en"),
            "ts": despues.get("ts"),
            "locales": sorted(lb),
        },
        "global": _comparar_metricas(ga, gb, elapsed_antes=ea,
                                     elapsed_despues=eb),
        "establecimientos": {},
    }
    for local in sorted(set(la) | set(lb), key=lambda x: (len(x), x)):
        da = la.get(local) or {}
        db = lb.get(local) or {}
        ea_l = da.get("transcurrido_s")
        eb_l = db.get("transcurrido_s")
        motivos = {}
        for grupo in ("discard", "defer", "admission", "admission_captura"):
            ma = (da.get("motivos") or {}).get(grupo) or {}
            mb = (db.get("motivos") or {}).get(grupo) or {}
            for motivo in sorted(set(ma) | set(mb)):
                motivos[f"{grupo}.{motivo}"] = _delta(
                    ma.get(motivo), mb.get(motivo))
        salida["establecimientos"][local] = {
            "nombre": db.get("nombre") or da.get("nombre") or f"local-{local}",
            "presente_antes": bool(antes.get("establecimientos", {})
                                   .get(local, {}).get("presente")),
            "presente_despues": bool(despues.get("establecimientos", {})
                                     .get(local, {}).get("presente")),
            "metricas": _comparar_metricas(
                da.get("metricas") or {}, db.get("metricas") or {},
                elapsed_antes=ea_l, elapsed_despues=eb_l),
            "motivos": motivos,
            "camaras": _comparar_camaras(da.get("camaras") or {},
                                         db.get("camaras") or {}),
        }
    return salida


def _tabla(cabeceras: list[str], filas: list[list]) -> str:
    celdas = [[str(c) for c in cabeceras]]
    celdas += [["—" if v is None or v == "" else str(v) for v in fila]
               for fila in filas]
    anchos = [max(len(fila[i]) for fila in celdas)
              for i in range(len(cabeceras))]
    lineas = []
    for i, fila in enumerate(celdas):
        lineas.append("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            lineas.append("  ".join("-" * a for a in anchos))
    return "\n".join(lineas)


def _fmt(v):
    if v is None:
        return None
    if isinstance(v, float):
        return f"{v:.2f}".rstrip("0").rstrip(".")
    return v


def _filas_metricas(metricas: dict) -> list[list]:
    filas = []
    for clave, d in metricas.items():
        filas.append([
            clave, _fmt(d.get("antes")), _fmt(d.get("despues")),
            _fmt(d.get("delta")), _fmt(d.get("delta_pct")),
            d.get("direccion") or "",
        ])
    return filas


def formatear_comparacion(rep: dict) -> str:
    """Tabla legible de la comparación global, por establecimiento y cámara."""
    lineas = [f"AVISO: {adv}" for adv in (rep.get("advertencias") or [])]
    lineas += [
        "== Comparación de captura V3 ==",
        f"antes:   {rep['antes'].get('generado_en')} "
        f"(locales {rep['antes'].get('locales')})",
        f"después: {rep['despues'].get('generado_en')} "
        f"(locales {rep['despues'].get('locales')})",
        "",
        "Métricas globales:",
        _tabla(["Métrica", "Antes", "Después", "Delta", "Δ%", "Dir."],
               _filas_metricas(rep.get("global") or {})),
    ]
    for local, est in (rep.get("establecimientos") or {}).items():
        lineas.append("")
        lineas.append(f"--- Establecimiento {local} ({est.get('nombre')}) ---")
        lineas.append(
            f"presente antes/después: {est.get('presente_antes')}/"
            f"{est.get('presente_despues')}")
        if est.get("metricas"):
            lineas.append(_tabla(
                ["Métrica", "Antes", "Después", "Delta", "Δ%", "Dir."],
                _filas_metricas(est["metricas"])))
        if est.get("motivos"):
            lineas.append("Motivos de rechazo:")
            lineas.append(_tabla(
                ["Motivo", "Antes", "Después", "Delta", "Δ%"],
                [[k, _fmt(d.get("antes")), _fmt(d.get("despues")),
                  _fmt(d.get("delta")), _fmt(d.get("delta_pct"))]
                 for k, d in est["motivos"].items()]))
        cams = est.get("camaras") or {}
        if cams:
            filas = []
            for cid, c in cams.items():
                cc = c.get("contadores") or {}
                mm = c.get("medidores") or {}
                filas.append([
                    cid, c.get("estado_antes"), c.get("estado_despues"),
                    _fmt((cc.get("events") or {}).get("delta")),
                    _fmt((cc.get("frames") or {}).get("delta")),
                    _fmt((cc.get("crossings") or {}).get("delta")),
                    _fmt((cc.get("reconnects") or {}).get("delta")),
                    _fmt((mm.get("fps_procesado_60s") or {}).get("delta")),
                    _fmt((mm.get("edad_frame_s") or {}).get("delta")),
                ])
            lineas.append("Cámaras (delta):")
            lineas.append(_tabla(
                ["Cam", "est_antes", "est_desp", "Δeventos", "Δframes",
                 "Δcruces", "Δrecon", "Δfps60", "Δedad_s"], filas))
    return "\n".join(lineas)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--antes", required=True, help="informe de referencia (JSON)")
    ap.add_argument("--despues", required=True, help="informe nuevo (JSON)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(argv)

    antes = cargar_informe(args.antes)
    despues = cargar_informe(args.despues)
    if not antes or not despues:
        print("error: no se pudo leer alguno de los informes",
              file=sys.stderr)
        return 1
    rep = comparar(antes, despues)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(formatear_comparacion(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
