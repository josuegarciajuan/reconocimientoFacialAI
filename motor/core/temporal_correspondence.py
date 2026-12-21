"""Correspondencia temporal DEMOSTRABLE entre dos fuentes de video (V4.4 U01.05).

Dadas dos series de marcas temporales (p. ej. substream y principal), empareja
cada frame de la primera con un frame de la segunda SOLO cuando la
correspondencia es demostrable. En cualquier caso dudoso devuelve ``None`` y el
motivo, nunca inventa una correspondencia.

Casos que deben quedar como NO demostrables (``demonstrable=False``):
  - timestamp ausente / no positivo;
  - timestamps repetidos (ambiguedad);
  - sin candidato dentro de la tolerancia o varios candidatos casi empatados;
  - discontinuidad temporal (hueco > gap_factor * mediana de dt) cerca del
    emparejamiento (p. ej. reconexion): el reloj no es continuo.

No se usa el contenido visual (reloj pintado) como reloj: solo evidencia de
procedencia (indices/ids originales) y marcas temporales.
"""
from __future__ import annotations

import statistics


def _valid(ts) -> float | None:
    try:
        if ts is None or ts == "":
            return None
        v = float(ts)
        # 0.0 es un instante valido (epoch/relativo); None/NaN/negativo = ausente.
        return v if v == v and v >= 0 else None
    except (TypeError, ValueError):
        return None


def _median_dt(ts_list: list[float | None]) -> float | None:
    dts = []
    prev = None
    for v in ts_list:
        if v is None:
            prev = None
            continue
        if prev is not None:
            d = v - prev
            if d > 0:
                dts.append(d)
        prev = v
    if not dts:
        return None
    return float(statistics.median(dts))


def discontinuities(ts_list, *, gap_factor: float = 3.0) -> set[int]:
    """Indices que abren un tramo tras un hueco > gap_factor * mediana(dt).

    Tambien marca el indice previo al hueco (zona de frontera) como no fiable
    para emparejar, porque el reloj no es continuo ahi.
    """
    vals = [_valid(t) for t in ts_list]
    med = _median_dt(vals)
    bad: set[int] = set()
    if med is None or med <= 0:
        return bad
    thr = float(gap_factor) * med
    for i in range(1, len(vals)):
        a, b = vals[i - 1], vals[i]
        if a is None or b is None:
            continue
        if (b - a) > thr:
            bad.add(i)
            bad.add(i - 1)
    return bad


def correspond_frames(src_ts, dst_ts, *, max_dt: float,
                      src_ids=None, dst_ids=None,
                      gap_factor: float = 3.0) -> list[dict]:
    """Empareja cada frame de `src_ts` con `dst_ts` de forma demostrable.

    Devuelve una lista (misma longitud que `src_ts`) de dicts:
    ``{"src_idx", "src_id", "dst_idx", "dst_id", "demonstrable", "reason"}``.
    """
    max_dt = float(max_dt)
    src_v = [_valid(t) for t in src_ts]
    dst_v = [_valid(t) for t in dst_ts]
    src_bad = discontinuities(src_ts, gap_factor=gap_factor)
    dst_bad = discontinuities(dst_ts, gap_factor=gap_factor)
    # Conteo de marcas repetidas (ambiguedad de identidad temporal).
    from collections import Counter
    src_rep = Counter(v for v in src_v if v is not None)
    dst_rep = Counter(v for v in dst_v if v is not None)

    out = []
    for i, ts in enumerate(src_v):
        rec = {"src_idx": i,
               "src_id": (src_ids[i] if src_ids is not None else None),
               "dst_idx": None, "dst_id": None,
               "demonstrable": False, "reason": ""}
        if ts is None:
            rec["reason"] = "sin_timestamp_origen"
            out.append(rec)
            continue
        if i in src_bad:
            rec["reason"] = "discontinuidad_origen"
            out.append(rec)
            continue
        if src_rep.get(ts, 0) > 1:
            rec["reason"] = "timestamp_origen_repetido"
            out.append(rec)
            continue
        cands = []
        for j, dts in enumerate(dst_v):
            if dts is None:
                continue
            diff = abs(dts - ts)
            if diff <= max_dt:
                cands.append((diff, j, dts))
        if not cands:
            rec["reason"] = "sin_correspondencia_en_tolerancia"
            out.append(rec)
            continue
        cands.sort(key=lambda c: c[0])
        best_diff, best_j, best_dts = cands[0]
        if len(cands) > 1:
            second_diff = cands[1][0]
            # Ambiguo solo si dos candidatos estan practicamente empatados
            # (p. ej. marco entre dos fotogramas); un vecino mas lejano dentro
            # de la tolerancia no impide el emparejamiento del más próximo.
            if abs(second_diff - best_diff) <= 0.1 * max_dt:
                rec["reason"] = "correspondencia_ambigua"
                out.append(rec)
                continue
        if best_j in dst_bad:
            rec["reason"] = "discontinuidad_destino"
            out.append(rec)
            continue
        if dst_rep.get(best_dts, 0) > 1:
            rec["reason"] = "timestamp_destino_repetido"
            out.append(rec)
            continue
        rec.update({"dst_idx": best_j,
                    "dst_id": (dst_ids[best_j] if dst_ids is not None else None),
                    "demonstrable": True, "reason": "ok"})
        out.append(rec)
    return out
