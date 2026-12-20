"""Oráculo independiente: calcula los intervalos esperados SOLO a partir de las declaraciones del
escenario (``Seg``) y de los parámetros de regla; no importa ni usa el analizador.

Cubre el caso limpio (sin ocultaciones, huecos ni escena vacía). Los casos con degradación se
comprueban con expectativas literales escritas en las pruebas.
"""
from __future__ import annotations

from .synthetic import ScenarioSpec, sample_times_us

RAISE_MS, LOWER_MS = 150, 200


def _merge(segs, side):
    out = []
    for s in sorted((s for s in segs if s.side == side and s.level == "up"), key=lambda s: s.t0_ms):
        if out and s.t0_ms <= out[-1][1]:
            out[-1][1] = max(out[-1][1], s.t1_ms)
        else:
            out.append([s.t0_ms, s.t1_ms])
    return out


def reference_for(spec: ScenarioSpec, raise_ms: int = RAISE_MS, lower_ms: int = LOWER_MS) -> list:
    if spec.hidden or spec.gaps or spec.no_subject or spec.delays or spec.low_q:
        raise NotImplementedError("oráculo solo para escenarios limpios; usar expectativas literales")
    grid = [t / 1000.0 for t in sample_times_us(spec)]
    end_stream = grid[-1]
    per_side = {}
    for side in ("left", "right"):
        eps = []
        for t0, t1 in _merge(spec.segs, side):
            start = first_start(grid, t0)          # primera muestra del tramo (el tiempo se mide en muestras)
            conf = next((g for g in grid if g >= start + raise_ms), None)
            if conf is None or conf >= t1:
                continue                       # elevación demasiado corta: no se confirma
            first_low = next((g for g in grid if g >= t1), None)
            closed = None if first_low is None else next((g for g in grid if g >= first_low + lower_ms), None)
            eps.append({"type": "arm.raised", "side": side, "start_ms": start,
                        "confirmed_at_ms": conf,
                        "end_ms": first_low if closed is not None else None,
                        "closed_at_ms": closed,
                        "start_observed": t0 > grid[0], "end_observed": closed is not None})
        per_side[side] = eps
    out = per_side["left"] + per_side["right"]
    for a in per_side["left"]:
        for b in per_side["right"]:
            lo = max(a["start_ms"], b["start_ms"])
            hi_a = a["end_ms"] if a["end_ms"] is not None else float("inf")
            hi_b = b["end_ms"] if b["end_ms"] is not None else float("inf")
            if lo < min(hi_a, hi_b):
                first = a if hi_a <= hi_b else b
                out.append({"type": "arms.raised_both", "side": "both", "start_ms": lo,
                            "confirmed_at_ms": max(a["confirmed_at_ms"], b["confirmed_at_ms"]),
                            "end_ms": first["end_ms"], "closed_at_ms": first["closed_at_ms"],
                            "start_observed": a["start_observed"] and b["start_observed"],
                            "end_observed": first["end_observed"]})
    return sorted(out, key=lambda e: (e["start_ms"], e["type"], e["side"]))


def first_start(grid, t0):
    return next(g for g in grid if g >= t0)
