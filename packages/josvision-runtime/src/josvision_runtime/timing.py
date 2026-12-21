"""Identidad de fotograma, dominios de reloj y contratos de cobertura temporal.

Reglas (heredadas del contrato ``josvision.obs/1``):

* Tiempo entero en microsegundos (``*_us``) y SIEMPRE con su dominio de reloj.
  Dos marcas solo se comparan o restan si declaran el mismo dominio.
* ``t_origin_us is None`` significa "el origen no se conoce". Nunca se inventa un
  timestamp de captura a partir del instante de recepcion: se declara la
  incertidumbre (``origin_known`` = False).
* Un fotograma se identifica por (ambito, camara, sesion, generacion, secuencia).
  Dos instancias (RF y Ojos) con el mismo id numerico de camara NUNCA colisionan.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional

US_PER_MS = 1000
US_PER_S = 1_000_000

# Estados de conexion de una fuente.
SOURCE_STATES = ("connecting", "streaming", "stalled", "disconnected", "stopped", "failed")

# Estados de cobertura temporal de una capacidad.
COVERAGE_STATES = (
    "OK",
    "DEGRADED",
    "EXPIRED",
    "INSUFFICIENT_COVERAGE",
    "SOURCE_LOST",
    "INFERENCE_OVERLOAD",
)


class ClockDomainError(ValueError):
    """Se intentaron comparar marcas de dominios de reloj distintos."""

    code = "clock_incomparable"


def comparable(clock_a: Optional[str], clock_b: Optional[str]) -> bool:
    """Dos marcas son comparables solo si declaran el mismo dominio no vacio."""
    return bool(clock_a) and clock_a == clock_b


def elapsed_us(a_us: int, clock_a: Optional[str], b_us: int, clock_b: Optional[str]) -> int:
    """``b - a`` en microsegundos. Exige el mismo dominio de reloj."""
    if not comparable(clock_a, clock_b):
        raise ClockDomainError(f"relojes no comparables: {clock_a!r} vs {clock_b!r}")
    return int(b_us) - int(a_us)


@dataclass(frozen=True)
class ClockDomain:
    """Descripcion de un dominio de reloj para los informes."""

    name: str
    monotonic: bool = True
    resolution_us: int = 1
    machine: str = "local"

    def as_dict(self) -> dict:
        return {"name": self.name, "monotonic": self.monotonic,
                "resolution_us": self.resolution_us, "machine": self.machine}


@dataclass(frozen=True)
class FrameIdentity:
    """Identidad completa de un fotograma; es la clave de la asociacion imagen-resultado."""

    scope: str                      # instancia logica: rf | ojos | lab
    camera_id: str
    session_id: str
    generation: int
    seq: int
    t_origin_us: Optional[int]
    origin_clock: Optional[str]
    t_err_us: Optional[int]         # None = error desconocido (no se finge 0)
    t_recv_us: int
    recv_clock: str
    width: int
    height: int
    fmt: str                        # jpeg | raw_rgb | raw_bgr | synthetic
    status: str = "ok"

    def __post_init__(self):
        for name in ("scope", "camera_id", "session_id", "recv_clock", "fmt"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v:
                raise ValueError(f"FrameIdentity: '{name}' debe ser texto no vacio")
        for name in ("generation", "seq", "t_recv_us", "width", "height"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"FrameIdentity: '{name}' debe ser entero")
        if self.generation < 0 or self.seq < 0 or self.t_recv_us < 0:
            raise ValueError("FrameIdentity: generacion/secuencia/tiempo no pueden ser negativos")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("FrameIdentity: tamano de fotograma invalido")
        if self.t_origin_us is not None:
            if isinstance(self.t_origin_us, bool) or not isinstance(self.t_origin_us, int):
                raise ValueError("FrameIdentity: t_origin_us debe ser entero o None")
            if self.t_origin_us < 0:
                raise ValueError("FrameIdentity: t_origin_us no puede ser negativo")
            if not self.origin_clock:
                raise ValueError("FrameIdentity: t_origin_us requiere origin_clock")
        if self.t_err_us is not None:
            if isinstance(self.t_err_us, bool) or not isinstance(self.t_err_us, int) or self.t_err_us < 0:
                raise ValueError("FrameIdentity: t_err_us debe ser entero >= 0 o None")

    # -- identidad -----------------------------------------------------------
    @property
    def frame_id(self) -> str:
        return f"{self.scope}:{self.camera_id}:{self.session_id}:g{self.generation}:{self.seq}"

    @property
    def source_key(self) -> tuple:
        """Clave logica de la fuente (independiente de la generacion)."""
        return (self.scope, self.camera_id, self.session_id)

    @property
    def generation_key(self) -> tuple:
        return (self.scope, self.camera_id, self.session_id, self.generation)

    @property
    def track_key(self) -> tuple:
        return (self.scope, self.camera_id, self.session_id, self.generation)

    @property
    def origin_known(self) -> bool:
        return self.t_origin_us is not None

    @property
    def timing_known(self) -> bool:
        return self.t_origin_us is not None and self.t_err_us is not None

    def same_frame(self, other: "FrameIdentity") -> bool:
        return (self.scope, self.camera_id, self.session_id, self.generation, self.seq) == (
            other.scope, other.camera_id, other.session_id, other.generation, other.seq)

    def matches(self, *, frame_id: str, generation: Optional[int] = None,
                seq: Optional[int] = None, scope: Optional[str] = None,
                camera_id: Optional[str] = None, session_id: Optional[str] = None) -> bool:
        if frame_id != self.frame_id:
            return False
        if generation is not None and generation != self.generation:
            return False
        if seq is not None and seq != self.seq:
            return False
        if scope is not None and scope != self.scope:
            return False
        if camera_id is not None and camera_id != self.camera_id:
            return False
        if session_id is not None and session_id != self.session_id:
            return False
        return True

    def origin_age_us(self, now_us: int, now_clock: str) -> Optional[int]:
        """Edad desde el origen, solo si el origen y el reloj son comparables."""
        if self.t_origin_us is None or not comparable(self.origin_clock, now_clock):
            return None
        return int(now_us) - int(self.t_origin_us)

    def recv_age_us(self, now_us: int, now_clock: str) -> Optional[int]:
        if not comparable(self.recv_clock, now_clock):
            return None
        return int(now_us) - int(self.t_recv_us)

    def as_dict(self) -> dict:
        return {
            "frame_id": self.frame_id, "scope": self.scope, "camera_id": self.camera_id,
            "session_id": self.session_id, "generation": self.generation, "seq": self.seq,
            "t_origin_us": self.t_origin_us, "origin_clock": self.origin_clock,
            "t_err_us": self.t_err_us, "t_recv_us": self.t_recv_us,
            "recv_clock": self.recv_clock, "width": self.width, "height": self.height,
            "fmt": self.fmt, "status": self.status,
            "origin_known": self.origin_known, "timing_known": self.timing_known,
        }


# --------------------------------------------------------------------------
# Traduccion entre dominios de reloj (offset + deriva + incertidumbre)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ClockEstimate:
    """Estimacion del instante de referencia: ``t_ref = t_local + offset + drift*(t_local-t0)``."""

    t_ref_us: int
    uncertainty_us: int
    method: str
    samples: int
    age_of_calibration_us: int
    drift_ppm: float


class OffsetTrack:
    """Calibracion de dos dominios de reloj con pares (t_ref, t_local).

    Nunca se presupone que dos relojes comparten origen. Si la fuente reinicia su
    reloj (salto brusco), se reinicia la calibracion y se marca ``restarted``.
    """

    def __init__(self, max_pairs: int = 64, jump_threshold_us: int = 500_000,
                 base_uncertainty_us: int = 5_000, max_extrapolation_us: int = 2_000_000):
        self._pairs: list[tuple[int, int]] = []
        self.max_pairs = int(max_pairs)
        self.jump_threshold_us = int(jump_threshold_us)
        self.base_uncertainty_us = int(base_uncertainty_us)
        self.max_extrapolation_us = int(max_extrapolation_us)
        self.restarts = 0

    def add_pair(self, t_ref_us: int, t_local_us: int) -> None:
        if self._pairs:
            last_ref = self._pairs[-1][0]
            if abs(int(t_ref_us) - last_ref) > self.jump_threshold_us and int(t_ref_us) < last_ref:
                # Reinicio del reloj de la fuente: se descarta la historia.
                self._pairs.clear()
                self.restarts += 1
        self._pairs.append((int(t_ref_us), int(t_local_us)))
        if len(self._pairs) > self.max_pairs:
            self._pairs = self._pairs[-self.max_pairs:]

    def _fit(self):
        if len(self._pairs) < 2:
            return None
        # Regresion lineal t_ref = a + b * t_local (minimos cuadrados).
        n = len(self._pairs)
        sx = sum(p[1] for p in self._pairs)
        sy = sum(p[0] for p in self._pairs)
        sxx = sum(p[1] * p[1] for p in self._pairs)
        sxy = sum(p[0] * p[1] for p in self._pairs)
        den = n * sxx - sx * sx
        if den == 0:
            return None
        b = (n * sxy - sx * sy) / den
        a = (sy - b * sx) / n
        residuals = [abs((a + b * x) - y) for y, x in self._pairs]
        return a, b, max(residuals), n

    def estimate(self, t_local_us: int, now_local_us: Optional[int] = None) -> Optional[ClockEstimate]:
        """Traduce ``t_local_us`` al dominio de referencia. ``None`` si no hay calibracion."""
        if not self._pairs:
            return None
        if len(self._pairs) == 1:
            offset = self._pairs[0][0] - self._pairs[0][1]
            age = abs((now_local_us if now_local_us is not None else t_local_us) - self._pairs[0][1])
            unc = self.base_uncertainty_us + age // 50
            return ClockEstimate(int(t_local_us) + int(offset), int(unc), "offset_only", 1,
                                 int(age), 0.0)
        fit = self._fit()
        if fit is None:
            offset = self._pairs[-1][0] - self._pairs[-1][1]
            return ClockEstimate(int(t_local_us) + int(offset), self.base_uncertainty_us,
                                 "offset_only", len(self._pairs), 0, 0.0)
        a, b, max_residual, n = fit
        t_ref = a + b * int(t_local_us)
        last_local = self._pairs[-1][1]
        age = abs((now_local_us if now_local_us is not None else t_local_us) - last_local)
        # Incertidumbre: residuo observado + deriva no modelada + envejecimiento.
        drift_unc = abs(b - 1.0) * abs(int(t_local_us) - last_local)
        unc = self.base_uncertainty_us + int(max_residual) + int(drift_unc) + age // 100
        drift_ppm = (b - 1.0) * 1e6
        method = "linear_fit" if n >= 3 else "two_point"
        return ClockEstimate(int(round(t_ref)), int(unc), method, n, int(age), float(drift_ppm))

    @property
    def calibrated(self) -> bool:
        return bool(self._pairs)

    def samples(self) -> int:
        return len(self._pairs)


# --------------------------------------------------------------------------
# Contratos de cobertura temporal por capacidad
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CoverageContract:
    """Que necesita una capacidad temporal para poder evaluar con evidencia.

    * ``min_rate_hz``: frecuencia minima de observaciones utiles.
    * ``max_gap_us``: hueco maximo tolerado entre observaciones consecutivas.
    * ``max_age_us``: edad maxima aceptable de la ultima observacion.
    * ``min_samples``: numero minimo de observaciones en la ventana.
    """

    min_rate_hz: float
    max_gap_us: int
    max_age_us: int
    min_samples: int = 2

    def __post_init__(self):
        if self.min_rate_hz <= 0 or self.max_gap_us <= 0 or self.max_age_us <= 0 or self.min_samples < 1:
            raise ValueError("CoverageContract: parametros fuera de rango")


@dataclass(frozen=True)
class CoverageEvaluation:
    state: str
    reason: str
    samples: int
    observed_rate_hz: Optional[float]
    max_gap_us: Optional[int]
    age_us: Optional[int]

    @property
    def evaluable(self) -> bool:
        return self.state == "OK"

    def as_dict(self) -> dict:
        return {"state": self.state, "reason": self.reason, "samples": self.samples,
                "observed_rate_hz": self.observed_rate_hz, "max_gap_us": self.max_gap_us,
                "age_us": self.age_us}


def evaluate_coverage(contract: CoverageContract, sample_times_us: Iterable[int], *,
                      now_us: int, source_lost: bool = False,
                      inference_overload: bool = False,
                      clock: Optional[str] = None) -> CoverageEvaluation:
    """Evalua cobertura temporal a partir de instantes de ORIGEN reales (mismo reloj).

    Prioridad: SOURCE_LOST > INFERENCE_OVERLOAD > EXPIRED > INSUFFICIENT_COVERAGE
    > DEGRADED > OK. Declarar ``INSUFFICIENT_COVERAGE`` no es un error: es la
    respuesta honesta cuando ya no hay evidencia para decidir.
    """
    times = sorted(int(t) for t in sample_times_us)
    samples = len(times)
    age = max(0, int(now_us) - times[-1]) if times else None
    max_gap = None
    rate = None
    if samples >= 2:
        max_gap = max(times[i + 1] - times[i] for i in range(samples - 1))
        span_us = times[-1] - times[0]
        rate = round((samples - 1) / (span_us / US_PER_S), 4) if span_us > 0 else None

    def out(state: str, reason: str) -> CoverageEvaluation:
        return CoverageEvaluation(state, reason, samples, rate, max_gap, age)

    if source_lost:
        return out("SOURCE_LOST", "source_lost")
    if inference_overload:
        return out("INFERENCE_OVERLOAD", "inference_overload")
    if samples == 0:
        return out("INSUFFICIENT_COVERAGE", "no_samples")
    if age is not None and age > contract.max_age_us:
        return out("EXPIRED", "age_exceeds_max")
    if samples < contract.min_samples:
        return out("INSUFFICIENT_COVERAGE", "too_few_samples")
    if max_gap is not None and max_gap > contract.max_gap_us:
        return out("INSUFFICIENT_COVERAGE", "gap_exceeds_max")
    if rate is not None and rate < contract.min_rate_hz:
        return out("DEGRADED", "rate_below_min")
    return out("OK", "")


def quantize_ms(value_us: Optional[int]) -> Optional[float]:
    """Microsegundos -> milisegundos con 3 decimales (para informes)."""
    if value_us is None:
        return None
    return round(value_us / US_PER_MS, 3)


def safe_int(value) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(round(value))
