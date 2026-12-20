"""LAB05.3 · Ritmo: desfase de los gestos respecto del pulso audible (independiente de forma).

* El desfase se mide contra el pulso más cercano (BPM fijo, origen conocido).
* La alineación para comparar forma NO borra el error temporal original: se informa aparte.
* Si ``t_err_us`` supera la tolerancia declarada, el ritmo queda «sin evaluar».
"""
from __future__ import annotations

from typing import Optional

from .choreo import beat_period_us


def pulse_times_us(bpm: float, *, origin_us: int = 0, count: int = 16) -> list:
    period = beat_period_us(bpm)
    return [int(round(origin_us + i * period)) for i in range(count)]


def detect_gesture_peaks(series, *, threshold: float, min_separation_us: int = 150_000) -> list:
    """Picos locales de una serie (t_us, valor) por encima de ``threshold`` (supresión lateral)."""
    pts = [(int(t), float(v)) for t, v in series]
    peaks = []
    for i in range(1, len(pts) - 1):
        t, v = pts[i]
        if v >= threshold and v >= pts[i - 1][1] and v >= pts[i + 1][1]:
            if peaks and t - peaks[-1][0] < min_separation_us:
                if v > peaks[-1][1]:
                    peaks[-1] = (t, v)
            else:
                peaks.append((t, v))
    return peaks


def rhythm_lags_us(peak_times_us, *, bpm: float, origin_us: int = 0,
                   beat_offset_us: int = 0, expected_times_us=None) -> dict:
    """Desfase con signo de cada pico (µs).

    Si ``expected_times_us`` se da (pulsos esperados 1:1 del gesto/coreografía), el desfase
    es ``pico_i − esperado_i`` (permite distinguir +300 ms de −200 ms). Sin él, se compara
    con el pulso más cercano (módulo del periodo).
    """
    period = beat_period_us(bpm)
    lags = []
    if expected_times_us is not None:
        exp = [int(t) for t in expected_times_us]
        for t, e in zip(peak_times_us, exp):
            lags.append(int(t) - e)
    else:
        for t in peak_times_us:
            rel = (int(t) - int(origin_us) - int(beat_offset_us)) / period
            nearest = round(rel)
            pulse = int(round(origin_us + beat_offset_us + nearest * period))
            lags.append(int(t) - pulse)
    if not lags:
        return {"n": 0, "lags_us": [], "mean_us": None, "mean_abs_us": None, "max_abs_us": None}
    mean = sum(lags) / len(lags)
    return {"n": len(lags), "lags_us": lags, "mean_us": int(round(mean)),
            "mean_abs_us": int(round(sum(abs(x) for x in lags) / len(lags))),
            "max_abs_us": max(abs(x) for x in lags)}


def evaluate_rhythm_sync(peak_times_us, *, bpm: float, origin_us: int = 0,
                         beat_offset_us: int = 0, t_err_us: int = 0,
                         tolerance_us: int = 150_000, expected_times_us=None) -> dict:
    if int(t_err_us) > int(tolerance_us):
        return {"evaluated": False, "reason": "timing_uncertain", "t_err_us": int(t_err_us),
                "tolerance_us": int(tolerance_us)}
    res = rhythm_lags_us(peak_times_us, bpm=bpm, origin_us=origin_us,
                         beat_offset_us=beat_offset_us, expected_times_us=expected_times_us)
    res.update({"evaluated": True, "reason": "", "t_err_us": int(t_err_us),
                "tolerance_us": int(tolerance_us)})
    return res


def _interp(series, t):
    """Interpolación lineal por vecino más cercano en una serie ordenada (t, v)."""
    if not series:
        return None
    best = min(series, key=lambda p: abs(p[0] - t))
    return best[1]


def align_series_to_reference(ref_series, obs_series, *, max_shift_us: int = 500_000,
                              step_us: int = 10_000) -> dict:
    """Desplazamiento que alinea la forma (obs desplazada = obs(t - shift)) con la referencia.

    Devuelve ``shift_us`` (positivo = la observación ocurrió más tarde) y el residuo medio.
    """
    ref = sorted((int(t), float(v)) for t, v in ref_series)
    obs = sorted((int(t), float(v)) for t, v in obs_series)
    if not ref or not obs:
        return {"evaluated": False, "reason": "empty_series", "shift_us": None, "residual": None}
    # normalizar amplitudes (forma) para que la amplitud no confunda la alineación
    rmax = max(abs(v) for _, v in ref) or 1.0
    omax = max(abs(v) for _, v in obs) or 1.0
    refn = [(t, v / rmax) for t, v in ref]
    obsn = [(t, v / omax) for t, v in obs]
    best_shift, best_res = None, float("inf")
    shift = -max_shift_us
    while shift <= max_shift_us:
        errs = []
        for t, v in refn:
            got = _interp(obsn, t + shift)
            if got is not None:
                errs.append(abs(got - v))
        if errs:
            res = sum(errs) / len(errs)
            if res < best_res:
                best_res, best_shift = res, shift
        shift += int(step_us)
    return {"evaluated": True, "shift_us": best_shift, "residual": round(best_res, 6),
            "step_us": int(step_us), "max_shift_us": int(max_shift_us)}
