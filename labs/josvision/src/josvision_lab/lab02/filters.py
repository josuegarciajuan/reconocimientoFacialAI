"""LAB02.3 · Filtros de suavizado de la señal de la pala (política de CONSUMIDOR).

El núcleo entrega la medición; el consumidor decide el filtro. Todos los filtros son causales
y reciben el instante explícito en microsegundos (sin reloj de pared).

Oráculos analíticos para una entrada escalonada 0 -> 1 muestreada con periodo ``T``:
* ``DirectFilter``: la salida vale 1 en la primera muestra del escalón (retraso 0).
* ``EmaFilter(alpha)``: tras k muestras ``y_k = 1 - (1-alpha)^k``; el primer cruce del 50 %
  ocurre en ``k50 = ceil(ln(0.5) / ln(1-alpha))`` muestras => retraso ``k50 * T``.
* ``OneEuroFilter(beta=0)``: con corte constante equivale a una EMA con
  ``alpha = 1 / (1 + (1/(2*pi*fc)) / dt)`` sobre muestreo uniforme (mismo oráculo).
"""
from __future__ import annotations

import math
from typing import Iterable, Optional


class DirectFilter:
    """Sin filtro: la salida es la señal directa."""

    name = "direct"

    def reset(self) -> None:
        return None

    def step(self, value: float, t_us: int) -> float:
        return float(value)


class EmaFilter:
    """Media exponencial (EMA) con ``alpha`` independiente del tiempo (para dt fijo)."""

    name = "ema"

    def __init__(self, alpha: float):
        if not 0.0 < float(alpha) <= 1.0:
            raise ValueError("alpha debe estar en (0, 1]")
        self.alpha = float(alpha)
        self._y: Optional[float] = None

    def reset(self) -> None:
        self._y = None

    def step(self, value: float, t_us: int) -> float:
        value = float(value)
        if self._y is None:
            self._y = value
        else:
            self._y = self._y + self.alpha * (value - self._y)
        return self._y


class OneEuroFilter:
    """Filtro 1-euro (Casiez et al.): corte adaptativo según la velocidad estimada."""

    name = "one_euro"

    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.0, d_cutoff: float = 1.0):
        if min_cutoff <= 0 or d_cutoff <= 0:
            raise ValueError("min_cutoff y d_cutoff deben ser > 0")
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self._x: Optional[float] = None
        self._dx = 0.0
        self._t_prev: Optional[int] = None

    def reset(self) -> None:
        self._x = None
        self._dx = 0.0
        self._t_prev = None

    @staticmethod
    def _alpha(cutoff: float, dt_s: float) -> float:
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt_s)

    def step(self, value: float, t_us: int) -> float:
        value = float(value)
        t_us = int(t_us)
        if self._x is None or self._t_prev is None:
            self._x, self._t_prev, self._dx = value, t_us, 0.0
            return value
        dt_s = max(1e-6, (t_us - self._t_prev) / 1_000_000.0)
        dx = (value - self._x) / dt_s
        a_d = self._alpha(self.d_cutoff, dt_s)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx
        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(cutoff, dt_s)
        x_hat = a * value + (1.0 - a) * self._x
        self._x, self._dx, self._t_prev = x_hat, dx_hat, t_us
        return x_hat


def ema_alpha_for_cutoff(cutoff_hz: float, period_us: int) -> float:
    """``alpha`` equivalente a un corte de 1-euro sobre muestreo uniforme."""
    dt_s = max(1e-6, period_us / 1_000_000.0)
    return OneEuroFilter._alpha(float(cutoff_hz), dt_s)


def ema_step_crossing_samples(alpha: float, fraction: float = 0.5) -> int:
    """Muestra (1-based) en la que una EMA cruza ``fraction`` tras un escalón 0 -> 1."""
    if alpha <= 0 or alpha > 1:
        raise ValueError("alpha debe estar en (0, 1]")
    if alpha == 1.0:
        return 1
    k = math.log(1.0 - fraction) / math.log(1.0 - alpha)
    return max(1, int(math.ceil(k - 1e-12)))


def ema_step_delay_us(alpha: float, period_us: int, fraction: float = 0.5) -> int:
    """Retraso (µs) del cruce de ``fraction`` para una EMA desde la primera muestra del escalón."""
    k = ema_step_crossing_samples(alpha, fraction)
    return (k - 1) * int(period_us)


def step_response(times_us: Iterable[int], values: Iterable[float], filt,
                  step_t_us: int, target: float, fraction: float = 0.5) -> dict:
    """Aplica ``filt`` a una serie y mide el retraso del primer cruce de ``fraction*target``."""
    filt.reset()
    outs = []
    threshold = fraction * float(target)
    first_cross_t = None
    for t, v in zip(times_us, values):
        y = filt.step(v, int(t))
        outs.append(y)
        if first_cross_t is None and int(t) >= int(step_t_us) and y >= threshold - 1e-12:
            first_cross_t = int(t)
    return {
        "filter": getattr(filt, "name", type(filt).__name__),
        "threshold": threshold,
        "crossed": first_cross_t is not None,
        "crossing_t_us": first_cross_t,
        "delay_us": None if first_cross_t is None else first_cross_t - int(step_t_us),
        "outputs": outs,
    }
