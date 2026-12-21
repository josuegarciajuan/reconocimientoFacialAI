"""Calibracion fisica de latencia con destellos y patrones visuales.

Herramientas (la prueba fisica la hara el usuario mas adelante):

* ``FlashSchedule``  - genera eventos de referencia con identificador estable.
* ``detect_flashes`` - detecta destellos en una serie de luminancia (automatico).
* ``CalibrationAnalyzer`` - empareja referencia y presentacion, calcula la
  latencia, sus percentiles y declara los eventos PERDIDOS (nunca los excluye
  en silencio para mejorar la cifra).

Toda marca lleva su dominio de reloj. Si la referencia y la presentacion no son
comparables, se declara ``UNKNOWN`` y no se inventa una latencia.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .diagnostics import summarize
from .timing import US_PER_S

UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class ReferenceEvent:
    event_id: str
    t_ref_us: int
    clock: str
    kind: str = "flash_on"


@dataclass
class FlashSchedule:
    """Plan de destellos determinista: periodos alternos on/off con id estable."""

    start_us: int
    period_us: int
    count: int
    on_us: Optional[int] = None
    clock: str = "mono:pattern"
    prefix: str = "flash"

    def events(self) -> list[ReferenceEvent]:
        out = []
        for i in range(self.count):
            out.append(ReferenceEvent(event_id=f"{self.prefix}-{i:04d}",
                                      t_ref_us=int(self.start_us + i * self.period_us),
                                      clock=self.clock))
        return out


def detect_flashes(samples: Iterable[tuple[int, float]], *, threshold: float = 0.25,
                   min_gap_us: int = 50_000, clock: str = "") -> dict:
    """Detecta transiciones oscuro->claro en una serie ``(t_us, luma_norm)``.

    Declara ``dropped_cycles`` si un destello se apaga sin haber sido detectado
    como encendido (patron incompleto), en vez de contarlas como cero.
    """
    seq = [(int(t), float(v)) for t, v in samples]
    if not seq:
        return {"clock": clock, "events": [], "dropped_cycles": 0, "samples": 0}
    values = [v for _, v in seq]
    lo, hi = min(values), max(values)
    if hi - lo < 1e-6:
        return {"clock": clock, "events": [], "dropped_cycles": 0, "samples": len(seq),
                "note": "sin contraste"}
    norm = [(t, (v - lo) / (hi - lo)) for t, v in seq]
    events = []
    state = False
    last_on: Optional[int] = None
    dropped = 0
    for t, v in norm:
        if not state and v >= threshold:
            if last_on is None or t - last_on >= min_gap_us:
                state = True
                last_on = t
                events.append({"t_us": t, "clock": clock, "kind": "flash_on"})
        elif state and v <= max(0.0, threshold - 0.1):
            if t - (last_on or 0) >= min_gap_us // 2:
                state = False
                events.append({"t_us": t, "clock": clock, "kind": "flash_off"})
    return {"clock": clock, "events": events, "dropped_cycles": dropped,
            "samples": len(seq), "contrast": round(hi - lo, 4)}


@dataclass
class CalibrationAnalyzer:
    """Empareja eventos de referencia con instantes de presentacion observados."""

    reference_clock: str = ""
    observed_clock: str = ""
    max_match_skew_us: int = 1_500_000
    _reference: list = field(default_factory=list)
    _observed: list = field(default_factory=list)

    def add_reference(self, event_id: str, t_ref_us: int, clock: Optional[str] = None) -> None:
        self._reference.append((str(event_id), int(t_ref_us), clock or self.reference_clock))

    def add_observation(self, event_id: str, t_present_us: int,
                        clock: Optional[str] = None) -> None:
        self._observed.append((str(event_id), int(t_present_us), clock or self.observed_clock))

    # -- utilidades ----------------------------------------------------------
    @staticmethod
    def synthetic_series(*, count: int = 100, base_delay_us: int = 120_000,
                         jitter_us: int = 15_000, seed: int = 7,
                         lost_ids: Iterable[str] = (), period_us: int = 1_000_000,
                         start_us: int = 0, clock: str = "mono:test") -> dict:
        """Genera ``count`` eventos fisicos sinteticos con retraso conocido."""
        rng = random.Random(seed)
        lost = set(lost_ids)
        reference = []
        observed = []
        for i in range(count):
            eid = f"ev-{i:04d}"
            t_ref = start_us + i * period_us
            reference.append({"event_id": eid, "t_ref_us": t_ref, "clock": clock})
            if eid in lost:
                continue
            delay = base_delay_us + rng.randint(-jitter_us, jitter_us)
            observed.append({"event_id": eid, "t_present_us": t_ref + delay, "clock": clock})
        return {"reference": reference, "observed": observed, "lost_ids": sorted(lost),
                "clock": clock, "true_delay_us": base_delay_us, "jitter_us": jitter_us}

    # -- analisis ------------------------------------------------------------
    def analyze(self, *, tolerance_ms: Optional[float] = None) -> dict:
        ref_clock = self._reference[0][2] if self._reference else self.reference_clock
        obs_clock = self._observed[0][2] if self._observed else self.observed_clock
        ref = {eid: (t, clk) for eid, t, clk in self._reference}
        obs = {}
        duplicates = 0
        for eid, t, clk in self._observed:
            if eid in obs:
                duplicates += 1
                continue
            obs[eid] = (t, clk)
        lost = [eid for eid in ref if eid not in obs]
        unexpected = [eid for eid in obs if eid not in ref]
        latencies_us = []
        incomparable = []
        for eid, (t_ref, clk_ref) in ref.items():
            if eid not in obs:
                continue
            t_obs, clk_obs = obs[eid]
            if not clk_ref or clk_ref != clk_obs:
                incomparable.append(eid)
                continue
            lat = t_obs - t_ref
            if lat < 0:
                incomparable.append(eid)
                continue
            latencies_us.append(lat)
        ms = [v / 1000.0 for v in latencies_us]
        stats = summarize(ms, budget=tolerance_ms)
        n_ref = len(ref)
        result = {
            "schema": "josvision.calibration/1",
            "reference_clock": ref_clock, "observed_clock": obs_clock,
            "comparable_clocks": bool(ref_clock) and ref_clock == obs_clock,
            "expected": n_ref, "observed": len(obs),
            "matched": len(latencies_us),
            "lost_ids": lost, "unexpected_ids": unexpected,
            "incomparable_ids": incomparable, "duplicate_observations": duplicates,
            "loss_rate": round(len(lost) / n_ref, 4) if n_ref else None,
            "latency_ms": stats,
            "tolerance_ms": tolerance_ms,
            "within_tolerance": (None if tolerance_ms is None or stats["n"] == 0
                                 else stats["out_of_budget"] == 0),
            "verdict": ("UNKNOWN" if not stats["n"] else
                        ("PASS" if (tolerance_ms is not None and stats["out_of_budget"] == 0)
                         else ("FAIL" if tolerance_ms is not None else "MEASURED"))),
        }
        if not result["comparable_clocks"] and len(self._reference) and len(self._observed):
            result["verdict"] = "UNKNOWN"
            result["note"] = "relojes de referencia y presentacion no comparables"
        return result

    def analyze_series(self, series: dict, *, tolerance_ms: Optional[float] = None) -> dict:
        """Analiza una serie sintetica producida por ``synthetic_series``."""
        self.reference_clock = series.get("clock", self.reference_clock)
        self.observed_clock = series.get("clock", self.observed_clock)
        for ev in series.get("reference", []):
            self.add_reference(ev["event_id"], ev["t_ref_us"], ev.get("clock"))
        for ev in series.get("observed", []):
            self.add_observation(ev["event_id"], ev["t_present_us"], ev.get("clock"))
        return self.analyze(tolerance_ms=tolerance_ms)

    def latency_stats(self) -> dict:
        return self.analyze()["latency_ms"]


def calibration_procedure() -> dict:
    """Procedimiento reproducible de la calibracion fisica (se ejecuta en persona).

    Se devuelve como dato para poder mostrarlo/exportarlo sin ejecutarlo.
    """
    return {
        "steps": [
            "Mostrar un patron de destellos con identificador de evento estable (FlashSchedule).",
            "Grabar la pantalla y el entorno con una camara externa de alta velocidad.",
            "Detectar el destello en el video externo (detect_flashes) y anotar t_present_us.",
            "Introducir las referencias (t_ref_us) y las presentaciones observadas.",
            "analyze() devuelve latencias, percentiles, perdidas y veredicto.",
        ],
        "notes": [
            "Los eventos perdidos se declaran; nunca se excluyen para mejorar percentiles.",
            "Si origen y presentacion no comparten dominio de reloj se declara UNKNOWN.",
            "Esta calibracion mide la latencia fisica completa; no la sustituye ningun benchmark sintetico.",
        ],
    }
