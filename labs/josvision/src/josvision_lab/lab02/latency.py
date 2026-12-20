"""LAB02.4 · Análisis de latencia física→pantalla (software de laboratorio).

La medición física requiere una segunda cámara (teléfono 120/240 FPS) que vea a la vez el
evento físico y la pantalla; aquí solo está el ANÁLISIS determinista de los pares
(evento físico, cambio en pantalla) con reloj común de la cámara externa, y su prueba con
oráculo sintético. ``LATENCIA_FISICA`` sigue SIN_MEDIR hasta tener esa toma.
"""
from __future__ import annotations

import math
from typing import Iterable, Optional


def percentile_nearest_rank(sorted_values: list, p: float) -> Optional[float]:
    """Percentil por rango más cercano (``ceil(p*n)``-ésimo valor). Determinista."""
    n = len(sorted_values)
    if not n:
        return None
    if not 0.0 < p <= 1.0:
        raise ValueError("p debe estar en (0,1]")
    rank = max(1, min(n, int(math.ceil(p * n))))
    return float(sorted_values[rank - 1])


def _slope_us_per_s(pairs: list) -> tuple:
    """Pendiente por mínimos cuadrados de la latencia (µs) frente al tiempo físico (s)."""
    n = len(pairs)
    if n < 2:
        return 0.0, None
    xs = [p[0] / 1_000_000.0 for p in pairs]
    ys = [float(p[1] - p[0]) for p in pairs]
    mx = sum(xs) / n
    my = sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0, None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    span_s = max(xs) - min(xs)
    return slope, slope * span_s


def analyze_latency(pairs: Iterable, *, expected_events: Optional[int] = None) -> dict:
    """Calcula p50/p95/máx, pendiente del retraso y muestras perdidas de los pares dados.

    ``pairs``: iterable de ``(t_fisico_us, t_pantalla_us)`` en el reloj de la cámara externa.
    """
    norm = []
    for pair in pairs:
        if isinstance(pair, dict):
            a, b = pair["t_physical_us"], pair["t_screen_us"]
        else:
            a, b = pair
        norm.append((int(a), int(b)))
    norm.sort()
    latencies = sorted(b - a for a, b in norm)
    n = len(latencies)
    slope, drift = _slope_us_per_s(norm)
    span_us = (norm[-1][0] - norm[0][0]) if n >= 2 else 0
    return {
        "n": n,
        "expected_events": None if expected_events is None else int(expected_events),
        "lost": None if expected_events is None else int(expected_events) - n,
        "min_us": latencies[0] if n else None,
        "p50_us": percentile_nearest_rank(latencies, 0.50),
        "p95_us": percentile_nearest_rank(latencies, 0.95),
        "max_us": latencies[-1] if n else None,
        "mean_us": (sum(latencies) / n) if n else None,
        "span_us": span_us,
        "slope_us_per_s": slope,
        "drift_over_span_us": drift,
        "increasing": bool(n >= 2 and slope > 0.0),
    }
