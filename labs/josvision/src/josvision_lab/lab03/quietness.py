"""LAB03.2 · Calibración de la quietud a partir de tomas de reposo (no de prueba).

El umbral final lo fija el operador (Josué); aquí solo se calculan percentiles 95/99 del
reposo por región, un margen mínimo sobre el ruido y la exigibilidad de puntos. Sin umbral
explícito, el consumidor de Dance Freeze se abstiene (nunca supone «quieto»).
"""
from __future__ import annotations

import math
from typing import Iterable, Optional

from .body_motion import REGIONS


def percentile_nearest_rank(sorted_values: list, p: float) -> Optional[float]:
    n = len(sorted_values)
    if not n:
        return None
    if not 0.0 < p <= 1.0:
        raise ValueError("p debe estar en (0,1]")
    rank = max(1, min(n, int(math.ceil(p * n))))
    return float(sorted_values[rank - 1])


def calibrate_quietness(rest_speeds_by_region: dict, *, margin_factor: float = 1.5,
                        min_threshold: float = 0.02) -> dict:
    """Propone umbral por región y global a partir de velocidades de reposo (sin None)."""
    out = {"regions": {}, "proposed_threshold_rel_s": None, "margin_factor": float(margin_factor),
           "min_threshold": float(min_threshold), "note": "propuesta; el umbral final lo fija el operador"}
    global_vals = []
    for r in REGIONS:
        vals = sorted(float(v) for v in rest_speeds_by_region.get(r, []) if v is not None)
        if not vals:
            out["regions"][r] = {"n": 0, "p95": None, "p99": None, "proposed_threshold": None}
            continue
        p95 = percentile_nearest_rank(vals, 0.95)
        p99 = percentile_nearest_rank(vals, 0.99)
        prop = max(min_threshold, round(p99 * margin_factor, 6))
        out["regions"][r] = {"n": len(vals), "p95": round(p95, 6), "p99": round(p99, 6),
                             "proposed_threshold": prop}
        global_vals.append(prop)
    if global_vals:
        out["proposed_threshold_rel_s"] = max(global_vals)
    return out


def quietness_decision(speeds: dict, threshold_rel_s: Optional[float], *,
                       required_regions=("trunk", "arms"), min_coverage: float = 0.5) -> dict:
    """Decide ``quiet``/``moving``/``unevaluated`` con motivo visible (no convierte en 0)."""
    if threshold_rel_s is None:
        return {"state": "unevaluated", "reason": "threshold_not_set", "motion_rel_s": None,
                "coverage": 0.0}
    usable = [r for r in required_regions if speeds.get(r) and speeds[r].get("usable")]
    coverage = len(usable) / max(1, len(required_regions))
    if coverage < min_coverage:
        reasons = sorted({speeds[r].get("reason") for r in required_regions
                          if speeds.get(r) and speeds[r].get("reason")}) or ["points_missing"]
        return {"state": "unevaluated", "reason": "low_coverage:" + ",".join(reasons),
                "motion_rel_s": None, "coverage": round(coverage, 4)}
    motion = max(float(speeds[r]["speed_rel_s"]) for r in usable)
    state = "quiet" if motion <= float(threshold_rel_s) else "moving"
    return {"state": state, "reason": "", "motion_rel_s": round(motion, 6),
            "coverage": round(coverage, 4)}
