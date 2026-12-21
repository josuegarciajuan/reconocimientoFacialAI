"""Contadores, estadistica, ventanas y diagnosticos del runtime de percepcion.

Nada aqui "mejora" una cifra: las muestras invalidas se reportan como ignoradas,
las ventanas cortas no ocultan el historial acumulado y los valores desconocidos
se representan con ``None`` (que la UI muestra como SIN MEDIR), nunca con 0.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .timing import US_PER_S

# Nombres canonicos de contadores (ver docs/josvision/realtime/contratos.md).
COUNTER_NAMES = (
    "frames_source_declared",      # fotogramas que la fuente declara/produce
    "frames_source_received",      # fotogramas nuevos recibidos por el runtime
    "frames_decoded",              # decodificados correctamente
    "frames_decode_failed",        # fallo de decodificacion (incluye en frames_failed)
    "frames_unique",               # identidad nueva (ambito,camara,sesion,generacion,seq)
    "frames_duplicated",           # identidad repetida identica (no se entrega)
    "frames_out_of_order",         # seq anterior a la ultima de su generacion
    "frames_invalid",              # fotograma malformado o identidad invalida
    "frames_selected",             # elegido por el planificador para inferir
    "frames_inference_started",
    "frames_inference_completed",
    "frames_inference_failed",     # inferencia fallida (incluye en frames_failed)
    "frames_published",            # resultado valido publicado como percepcion vigente
    "frames_rendered",             # presentado por un consumidor visual (informe del cliente)
    "frames_replaced",             # sustituido por uno mas reciente antes de seleccionarse
    "frames_dropped",              # seleccionado y descartado antes de inferir (plazo/saturacion)
    "frames_result_dropped",       # resultado completado pero rechazado (calidad, capacidad...)
    "frames_expired",              # resultado caducado antes de publicarse o usarse
    "frames_out_of_order_results", # resultado de inferencia que llega tarde/desordenado
    "frames_mismatch",             # resultado que no corresponde a su fotograma
    "frames_failed",               # suma de fallos (decode + inference + invalidos)
)

# Ecuaciones de reconciliacion. Cada lista es el lado derecho de "=".
EQUATIONS = (
    ("source_received", ["unique", "duplicated", "out_of_order", "invalid"]),
    ("unique", ["selected", "replaced", "unselected_pending"]),
    ("selected", ["inference_started", "dropped", "selected_pending"]),
    ("inference_started", ["inference_completed", "inference_failed", "inference_inflight"]),
    ("inference_completed", ["published", "expired", "result_dropped", "completed_pending"]),
    ("decoded", ["unique", "decode_failed"]),
)


class FrameCounters:
    """Contadores monotonos con reconciliacion explicita."""

    def __init__(self):
        self._c = {name: 0 for name in COUNTER_NAMES}

    def inc(self, name: str, n: int = 1) -> None:
        if name not in self._c:
            raise KeyError(f"contador desconocido: {name}")
        if n < 0:
            raise ValueError("un contador no decrece")
        self._c[name] += int(n)

    def get(self, name: str) -> int:
        return self._c[name]

    def as_dict(self) -> dict:
        return dict(self._c)

    def copy(self) -> "FrameCounters":
        out = FrameCounters()
        out._c = dict(self._c)
        return out

    def reconcile(self, **pending) -> dict:
        """Comprueba que cada fotograma tiene destino explicable en cada etapa.

        ``pending`` admite: ``unselected_pending``, ``selected_pending``,
        ``inference_inflight``, ``completed_pending``. Sin argumentos se asume 0
        (pipeline en reposo). Devuelve ``{"ok", "unexplained", "equations"}``.
        """
        c = self._c
        extra = {
            "unselected_pending": int(pending.get("unselected_pending", 0) or 0),
            "selected_pending": int(pending.get("selected_pending", 0) or 0),
            "inference_inflight": int(pending.get("inference_inflight", 0) or 0),
            "completed_pending": int(pending.get("completed_pending", 0) or 0),
        }
        unknown = set(pending) - set(extra)
        if unknown:
            raise KeyError(f"pending desconocido: {sorted(unknown)}")
        alias = {
            "source_received": "frames_source_received",
            "unique": "frames_unique",
            "duplicated": "frames_duplicated",
            "out_of_order": "frames_out_of_order",
            "invalid": "frames_invalid",
            "selected": "frames_selected",
            "replaced": "frames_replaced",
            "dropped": "frames_dropped",
            "inference_started": "frames_inference_started",
            "inference_completed": "frames_inference_completed",
            "inference_failed": "frames_inference_failed",
            "published": "frames_published",
            "expired": "frames_expired",
            "result_dropped": "frames_result_dropped",
            "decoded": "frames_decoded",
            "decode_failed": "frames_decode_failed",
        }
        value = lambda key: extra[key] if key in extra else c[alias[key]]
        equations = []
        unexplained = 0
        for lhs, parts in EQUATIONS:
            left = value(lhs)
            right = sum(value(p) for p in parts)
            delta = left - right
            if delta != 0:
                unexplained += abs(delta)
            equations.append({
                "lhs": lhs, "value": left, "rhs": list(parts),
                "rhs_value": right, "delta": delta,
            })
        return {"ok": unexplained == 0, "unexplained": unexplained, "equations": equations}

    def check_failed_sum(self) -> bool:
        """``frames_failed`` debe ser la suma de sus causas conocidas."""
        return self._c["frames_failed"] == (
            self._c["frames_decode_failed"] + self._c["frames_inference_failed"]
            + self._c["frames_invalid"])


# --------------------------------------------------------------------------
# Estadistica robusta
# --------------------------------------------------------------------------

def _valid_values(values: Iterable) -> tuple[list[float], int, int]:
    good: list[float] = []
    ignored_invalid = 0
    ignored_negative = 0
    for v in values:
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            ignored_invalid += 1
            continue
        if not math.isfinite(float(v)):
            ignored_invalid += 1
            continue
        if float(v) < 0:
            ignored_negative += 1
            continue
        good.append(float(v))
    return good, ignored_invalid, ignored_negative


def percentile(sorted_values: list[float], p: float) -> float:
    """Percentil por rango mas cercano (misma convencion que bench.js)."""
    if not sorted_values:
        raise ValueError("lista vacia")
    p = min(100.0, max(0.0, float(p)))
    i = math.ceil((p / 100.0) * len(sorted_values)) - 1
    i = min(len(sorted_values) - 1, max(0, i))
    return sorted_values[i]


def summarize(values: Iterable, *, budget: Optional[float] = None) -> dict:
    """Resumen estadistico. Valores no finitos/negativos se cuentan como ignorados."""
    good, ignored_invalid, ignored_negative = _valid_values(values)
    good.sort()
    n = len(good)
    out = {
        "n": n, "ignored_invalid": ignored_invalid, "ignored_negative": ignored_negative,
        "mean": None, "median": None, "p50": None, "p90": None, "p95": None, "p99": None,
        "max": None, "min": None, "stdev": None, "jitter": None,
        "budget": budget, "out_of_budget": None, "out_of_budget_fraction": None,
    }
    if n == 0:
        return out
    mean = sum(good) / n
    var = sum((v - mean) ** 2 for v in good) / n if n else 0.0
    jitter = None
    if n >= 2:
        jitter = sum(abs(good[i + 1] - good[i]) for i in range(n - 1)) / (n - 1)
    out.update({
        "mean": round(mean, 3),
        "median": round(percentile(good, 50), 3),
        "p50": round(percentile(good, 50), 3),
        "p90": round(percentile(good, 90), 3),
        "p95": round(percentile(good, 95), 3),
        "p99": round(percentile(good, 99), 3),
        "max": round(good[-1], 3),
        "min": round(good[0], 3),
        "stdev": round(math.sqrt(var), 3),
        "jitter": round(jitter, 3) if jitter is not None else None,
    })
    if budget is not None:
        over = sum(1 for v in good if v > budget)
        out["out_of_budget"] = over
        out["out_of_budget_fraction"] = round(over / n, 4)
    return out


def slope_per_s(values: Iterable, timestamps_us: Optional[Iterable] = None) -> Optional[float]:
    """Pendiente (unidades/s) por minimos cuadrados. ``None`` si no hay datos suficientes."""
    vals = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(float(v))]
    if len(vals) < 3:
        return None
    if timestamps_us is None:
        xs = [float(i) for i in range(len(vals))]
        scale = 1.0
    else:
        ts = [float(t) for t in timestamps_us]
        if len(ts) != len(vals):
            raise ValueError("timestamps y valores deben tener la misma longitud")
        xs = [(t - ts[0]) / US_PER_S for t in ts]
        scale = 1.0
    n = len(vals)
    sx = sum(xs)
    sy = sum(vals)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, vals))
    den = n * sxx - sx * sx
    if den == 0:
        return None
    return round(((n * sxy - sx * sy) / den) * scale, 6)


class TimeSeries:
    """Serie temporal acotada (ventanas corta, reciente y acumulada). Segura entre hilos."""

    def __init__(self, *, short_s: float = 2.0, recent_s: float = 10.0, max_samples: int = 4096):
        self.short_us = int(short_s * US_PER_S)
        self.recent_us = int(recent_s * US_PER_S)
        self.max_samples = int(max_samples)
        self._lock = threading.RLock()
        self._t: list[int] = []
        self._v: list[float] = []

    def add(self, t_us: int, value: Optional[float]) -> None:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        if not math.isfinite(float(value)):
            return
        with self._lock:
            self._t.append(int(t_us))
            self._v.append(float(value))
            if len(self._t) > self.max_samples:
                self._t = self._t[-self.max_samples:]
                self._v = self._v[-self.max_samples:]

    def _snapshot(self) -> tuple[list[int], list[float]]:
        with self._lock:
            return list(self._t), list(self._v)

    @staticmethod
    def _window_of(times: list[int], vals: list[float], now_us: int, span_us: Optional[int]):
        if span_us is None:
            return vals, times
        lo = int(now_us) - int(span_us)
        pairs = [(t, v) for t, v in zip(times, vals) if t >= lo]
        return [v for _t, v in pairs], [t for t, _v in pairs]

    def _window(self, now_us: int, span_us: Optional[int]):
        times, vals = self._snapshot()
        return self._window_of(times, vals, now_us, span_us)

    def summary(self, *, now_us: Optional[int] = None, budget: Optional[float] = None) -> dict:
        times, vals = self._snapshot()
        if now_us is not None:
            vals, times = self._window_of(times, vals, now_us, self.recent_us)
        out = summarize(vals, budget=budget)
        out["trend_per_s"] = slope_per_s(vals, times) if len(vals) >= 3 else None
        return {"recent": out}

    def all_windows(self, now_us: int, *, budget: Optional[float] = None) -> dict:
        times, vals_all = self._snapshot()
        short_vals, _ = self._window_of(times, vals_all, now_us, self.short_us)
        recent_vals, _ = self._window_of(times, vals_all, now_us, self.recent_us)
        short = summarize(short_vals, budget=budget)
        recent = summarize(recent_vals, budget=budget)
        cumulative = summarize(vals_all, budget=budget)
        out = {
            "short": short, "recent": recent, "cumulative": cumulative,
            "growth_recent_ms": None,
        }
        if short["mean"] is not None and recent["mean"] is not None:
            out["growth_recent_ms"] = round(short["mean"] - recent["mean"], 3)
        cumulative["trend_per_s"] = slope_per_s(vals_all, times) if len(vals_all) >= 3 else None
        return out

    def __len__(self) -> int:
        with self._lock:
            return len(self._v)

    def values(self) -> list[float]:
        with self._lock:
            return list(self._v)


# --------------------------------------------------------------------------
# Diagnosticos basados en evidencia
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str            # blocking | warning | info
    confirmed: bool          # True = confirmado por evidencia; False = causa sospechada
    message: str
    evidence: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "confirmed": self.confirmed,
                "message": self.message, "evidence": dict(self.evidence)}


DIAGNOSTIC_CODES = (
    "SOURCE_FPS_TOO_LOW",
    "SOURCE_STALLED",
    "SOURCE_TIMING_UNKNOWN",
    "SOURCE_BUFFERING_SUSPECTED",
    "DECODER_TOO_SLOW",
    "INFERENCE_TOO_SLOW",
    "INFERENCE_OVERLOAD",
    "TRANSPORT_TOO_SLOW",
    "RENDER_TOO_SLOW",
    "TEMPORAL_COVERAGE_INSUFFICIENT",
    "FRAME_RESULT_MISMATCH",
    "LATENCY_ACCUMULATING",
    "LATENCY_TOO_HIGH",
    "CLOCK_UNCERTAINTY",
    "RESOURCE_LIMIT",
    "PROFILE_NOT_SATISFIED",
)


def diagnose(snapshot: dict) -> list[Diagnostic]:
    """Diagnostico automatico a partir de un snapshot estructurado del motor.

    Solo se atribuye ``confirmed=True`` cuando el dato que lo demuestra existe y
    supera el umbral. Si no hay evidencia suficiente no se emite un diagnostico
    de causa: ``PROFILE_NOT_SATISFIED`` resume el incumplimiento.
    """
    out: list[Diagnostic] = []
    profile = snapshot.get("profile") or {}
    budget_ms = profile.get("max_p95_ms")
    min_input = profile.get("min_input_fps")
    min_perception = profile.get("min_perception_fps")

    src = snapshot.get("source") or {}
    fps = src.get("measured_fps")
    if min_input is not None and fps is not None and fps < float(min_input):
        out.append(Diagnostic("SOURCE_FPS_TOO_LOW", "blocking", True,
                              f"fuente a {fps} FPS < minimo {min_input} FPS",
                              {"measured_fps": fps, "min_input_fps": min_input}))
    if src.get("stalled"):
        out.append(Diagnostic("SOURCE_STALLED", "blocking", True,
                              "la fuente no entrega fotogramas nuevos", {}))
    if src.get("timing_known") is False:
        out.append(Diagnostic("SOURCE_TIMING_UNKNOWN", "warning", True,
                              "la fuente no aporta tiempo de origen fiable; la latencia fisica no puede certificarse",
                              {"source_kind": src.get("kind")}))
    if src.get("buffering_suspected"):
        out.append(Diagnostic("SOURCE_BUFFERING_SUSPECTED", "warning", False,
                              "retraso aparente antes del receptor (correlacion, no causa confirmada)",
                              src.get("buffering_evidence") or {}))

    proc = snapshot.get("processing") or {}
    inflight = proc.get("inference_p95_ms")
    if budget_ms is not None and inflight is not None:
        if inflight > float(budget_ms):
            out.append(Diagnostic("INFERENCE_TOO_SLOW", "blocking", True,
                                  f"inferencia p95 {inflight} ms > presupuesto {budget_ms} ms",
                                  {"inference_p95_ms": inflight, "budget_ms": budget_ms}))
        elif inflight > float(budget_ms) * 0.6:
            out.append(Diagnostic("INFERENCE_TOO_SLOW", "warning", False,
                                  "la inferencia consume la mayor parte del presupuesto",
                                  {"inference_p95_ms": inflight, "budget_ms": budget_ms}))
    if proc.get("saturation"):
        out.append(Diagnostic("INFERENCE_OVERLOAD", "blocking", True,
                              "saturacion del planificador de inferencia",
                              {"rejected": proc.get("overload_rejections")}))
    per_fps = proc.get("perception_fps")
    if min_perception is not None and per_fps is not None and per_fps < float(min_perception):
        out.append(Diagnostic("INFERENCE_TOO_SLOW", "blocking", True,
                              f"percepcion efectiva {per_fps} FPS < minimo {min_perception} FPS",
                              {"perception_fps": per_fps, "min_perception_fps": min_perception}))
    dec = proc.get("decode_p95_ms")
    if budget_ms is not None and dec is not None and dec > float(budget_ms) * 0.5:
        out.append(Diagnostic("DECODER_TOO_SLOW", "warning", True,
                              f"decodificacion p95 {dec} ms",
                              {"decode_p95_ms": dec}))

    lat = snapshot.get("latency") or {}
    internal = lat.get("internal") or {}
    p95 = internal.get("p95")
    if budget_ms is not None and p95 is not None and p95 > float(budget_ms):
        accum = bool(lat.get("accumulating"))
        out.append(Diagnostic("LATENCY_ACCUMULATING" if accum else "LATENCY_TOO_HIGH",
                              "blocking", True,
                              "latencia interna p95 fuera de presupuesto"
                              + (" y creciente" if accum else ""),
                              {"p95_ms": p95, "budget_ms": budget_ms,
                               "trend_per_s": internal.get("trend_per_s")}))
    transport = (lat.get("transport") or {}).get("p95")
    if budget_ms is not None and transport is not None and transport > float(budget_ms):
        out.append(Diagnostic("TRANSPORT_TOO_SLOW", "blocking", True,
                              f"transporte p95 {transport} ms",
                              {"transport_p95_ms": transport}))
    render = (lat.get("render") or {}).get("p95")
    if budget_ms is not None and render is not None and render > float(budget_ms):
        out.append(Diagnostic("RENDER_TOO_SLOW", "blocking", True,
                              f"representacion p95 {render} ms", {"render_p95_ms": render}))

    cov = snapshot.get("coverage") or {}
    if cov.get("state") in ("INSUFFICIENT_COVERAGE", "EXPIRED", "SOURCE_LOST"):
        out.append(Diagnostic("TEMPORAL_COVERAGE_INSUFFICIENT", "blocking",
                              cov.get("state") in ("EXPIRED", "SOURCE_LOST"),
                              f"cobertura temporal {cov.get('state')}: {cov.get('reason')}",
                              {"state": cov.get("state"), "reason": cov.get("reason")}))
    sync = snapshot.get("synchronization") or {}
    mism = sync.get("mismatches")
    if mism:
        out.append(Diagnostic("FRAME_RESULT_MISMATCH", "blocking", True,
                              f"{mism} resultados no correspondian a su fotograma",
                              {"mismatches": mism}))
    unc = (lat.get("cli_uncertainty_us"))
    if unc is None:
        unc = lat.get("uncertainty_us")
    if budget_ms is not None and unc is not None and unc > int(budget_ms) * 500:
        out.append(Diagnostic("CLOCK_UNCERTAINTY", "warning", True,
                              "incertidumbre temporal mayor que el presupuesto",
                              {"uncertainty_ms": round(unc / 1000.0, 3)}))
    res = snapshot.get("resources") or {}
    if res.get("limited"):
        out.append(Diagnostic("RESOURCE_LIMIT", "warning", True,
                              "limite de recursos alcanzado", res.get("limited_by") or {}))

    verdict = snapshot.get("verdict") or {}
    if verdict and not verdict.get("satisfied", True):
        out.append(Diagnostic("PROFILE_NOT_SATISFIED", "blocking", True,
                              "el perfil solicitado no se cumple",
                              {"reasons": verdict.get("reasons", [])}))
    return out


def summarize_diagnostics(diags: Iterable[Diagnostic]) -> dict:
    items = [d.as_dict() for d in diags]
    return {
        "items": items,
        "confirmed": [d["code"] for d in items if d["confirmed"]],
        "suspected": [d["code"] for d in items if not d["confirmed"]],
        "blocking": [d["code"] for d in items if d["severity"] == "blocking"],
    }
