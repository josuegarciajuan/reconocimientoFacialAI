"""LAB02.1 · Calibración del retraso de captura con destellos (software de laboratorio).

* ``detect_flash_frames``: sobre una serie de brillo (p. ej. media del fotograma o de una
  ROI) con sus instantes, devuelve los instantes del primer fotograma de cada destello.
* ``pair_flash_events``: empareja cada instante físico conocido del destello con el primer
  fotograma que lo muestra (ventana máxima declarada); cuenta los no emparejados.
* ``calibrate_flash_delay``: resumen con ``estimate_capture_delay`` + ``t_err_us``
  declarable (máximo entre sigma y p95−mediana, nunca 0 si hay dispersión).

Nada de esto mide por sí solo una cámara real: la toma física (30 destellos) es del operador.
"""
from __future__ import annotations

import statistics
from typing import Iterable, Optional

from ..lab02.live_camera import estimate_capture_delay


def _median(values):
    return statistics.median(values) if values else 0.0


def detect_flash_frames(times_us: Iterable, brightness: Iterable, *, threshold: Optional[float] = None,
                        factor: float = 1.6, min_peak_delta: float = 5.0) -> list:
    """Instantes (µs) del primer fotograma de cada destello en una serie de brillo.

    ``threshold`` explícito o ``mediana + max(min_peak_delta, (factor-1)*mediana)``.
    Los fotogramas consecutivos por encima del umbral forman un único destello.
    """
    ts = [int(t) for t in times_us]
    bs = [float(b) for b in brightness]
    if len(ts) != len(bs):
        raise ValueError("times_us y brightness deben tener la misma longitud")
    if not ts:
        return []
    base = _median(bs)
    if threshold is None:
        threshold = base + max(float(min_peak_delta), (float(factor) - 1.0) * abs(base))
    flashes = []
    in_flash = False
    for t, b in zip(ts, bs):
        if b >= threshold:
            if not in_flash:
                flashes.append(t)
                in_flash = True
        else:
            in_flash = False
    return flashes


def pair_flash_events(event_times_us: Iterable, flash_times_us: Iterable, *,
                      search_window_us: int = 500_000) -> dict:
    """Empareja cada evento físico con el primer destello observado en ``[evento, evento+ventana]``."""
    events = sorted(int(t) for t in event_times_us)
    flashes = sorted(int(t) for t in flash_times_us)
    pairs, missed = [], []
    j = 0
    for ev in events:
        while j < len(flashes) and flashes[j] < ev:
            j += 1
        if j < len(flashes) and flashes[j] <= ev + int(search_window_us):
            pairs.append((ev, flashes[j]))
            j += 1
        else:
            missed.append(ev)
    return {"pairs": pairs, "missed_events": missed, "n_events": len(events),
            "n_pairs": len(pairs), "search_window_us": int(search_window_us)}


def calibrate_flash_delay(pairs: Iterable) -> dict:
    """Resumen del retraso de captura y ``t_err_us`` declarable (nunca 0 con dispersión)."""
    est = estimate_capture_delay(pairs)
    if not est["n"]:
        est.update({"t_err_us": None, "usable": False,
                    "note": "sin pares: no se puede calibrar"})
        return est
    delay_spread = max(0, (est["p95_us"] or 0) - (est["median_us"] or 0))
    err = max(int(est["sigma_us"] or 0), int(delay_spread))
    est.update({"t_err_us": err, "usable": est["n"] >= 3,
                "note": "mediana como retraso; t_err = max(sigma, p95-mediana); requiere >=3 destellos"})
    return est
