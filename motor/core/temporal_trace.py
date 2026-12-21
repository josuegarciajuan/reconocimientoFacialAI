"""Trazabilidad temporal explicita de un pase (V4.4 U01.03).

Distingue 8 tiempos que NO deben confundirse ni sobrescribirse entre si:

  captura_origen, recepcion, decodificacion, movimiento,
  candidato, solicitud_hq, procesamiento, publicacion.

Reglas:
  - Un tiempo desconocido es ``None`` (nunca se rellena con la hora actual).
  - El timestamp de captura de origen NO se sobrescribe con la hora local.
  - Relojes de dominios distintos (p. ej. monotono local vs ts del dispositivo)
    no se comparan como si fueran el mismo dominio: aqui solo se transportan,
    no se restan entre dominios.
"""
from __future__ import annotations

# Nombres canonicos de los tiempos (orden logico).
TIEMPOS = (
    "captura_origen",
    "recepcion",
    "decodificacion",
    "movimiento",
    "candidato",
    "solicitud_hq",
    "procesamiento",
    "publicacion",
)


def _num(v):
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if f == f else None  # descarta NaN
    except (TypeError, ValueError):
        return None


def build_temporal_trace(*, captura_origen=None, recepcion=None,
                         decodificacion=None, movimiento=None,
                         candidato=None, solicitud_hq=None,
                         procesamiento=None, publicacion=None,
                         dominio_captura=None) -> dict:
    """Construye el bloque de trazabilidad temporal sin inventar valores.

    Cada campo no suministrado queda en ``None`` (desconocido). ``dominio_
    captura`` documenta de que dominio procede `captura_origen` (p. ej.
    "dispositivo", "monotonico", "desconocido").
    """
    out = {k: _num(v) for k, v in (
        ("captura_origen", captura_origen),
        ("recepcion", recepcion),
        ("decodificacion", decodificacion),
        ("movimiento", movimiento),
        ("candidato", candidato),
        ("solicitud_hq", solicitud_hq),
        ("procesamiento", procesamiento),
        ("publicacion", publicacion),
    )}
    out["dominio_captura"] = str(dominio_captura or "desconocido")
    out["desconocidos"] = [k for k in TIEMPOS if out.get(k) is None]
    return out


def merge_temporal_trace(base: dict | None, extra: dict | None) -> dict:
    """Fusiona dos trazas SIN sobrescribir un valor conocido con otro.

    Un campo ya conocido (no None) en `base` nunca se pisa por `extra`: evita
    que un proceso posterior reemplace, p. ej., el tiempo de captura de origen.
    """
    out = dict(base or {})
    for k, v in (extra or {}).items():
        if k not in TIEMPOS:
            if k not in out:
                out[k] = v
            continue
        val = _num(v)
        if out.get(k) is None and val is not None:
            out[k] = val
    out["desconocidos"] = [k for k in TIEMPOS if out.get(k) is None]
    return out


def from_sidecar_fields(d: dict) -> dict:
    """Extrae la traza temporal de los campos planos de una decision/ctx.

    No fabrica `captura_origen`: si el pass no trae un ts de origen explicito,
    queda desconocido (el `ts`/`capture_ts` del pipeline es de recepcion/
    candidato, no de captura del dispositivo).
    """
    def _first(*keys):
        for k in keys:
            if isinstance(d, dict) and d.get(k) is not None:
                return d.get(k)
        return None
    return build_temporal_trace(
        captura_origen=_first("ts_captura_origen", "ts_origen"),
        recepcion=_first("ts_recepcion", "ts_received", "capture_ts", "ts"),
        decodificacion=_first("ts_decodificacion"),
        movimiento=_first("ts_movimiento"),
        candidato=_first("ts_candidato", "ts"),
        solicitud_hq=_first("ts_solicitud_hq"),
        procesamiento=_first("ts_procesamiento"),
        publicacion=_first("ts_publicacion"),
        dominio_captura=_first("dominio_captura"),
    )
