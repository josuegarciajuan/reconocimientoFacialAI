"""Tiempo explícito: enteros en microsegundos y dominios de reloj con nombre.

Reglas del contrato:
* Toda marca es un ``int`` de microsegundos (``*_us``) y viene con el dominio de reloj
  (``clock``) al que pertenece. Solo se comparan o restan marcas del MISMO dominio.
* Las duraciones locales se miden con un reloj monótono, nunca con hora de pared.
* En LAB00 el reloj es virtual e inyectable: avanza sin dormir.
"""
from __future__ import annotations

import time

US_PER_MS = 1000
US_PER_S = 1_000_000


def ms(value: float) -> int:
    """Milisegundos -> microsegundos enteros (redondeo al más cercano)."""
    return int(round(value * US_PER_MS))


def comparable(clock_a: str | None, clock_b: str | None) -> bool:
    """Dos marcas son comparables solo si declaran el mismo dominio no vacío."""
    return bool(clock_a) and clock_a == clock_b


class Clock:
    """Reloj de sesión. ``domain`` identifica el dominio de sus marcas."""

    domain: str = "clock:unset"

    def now_us(self) -> int:  # pragma: no cover - interfaz
        raise NotImplementedError

    def advance_to(self, t_us: int) -> int:
        """Avanza (nunca retrocede). Devuelve el instante resultante."""
        raise NotImplementedError


class VirtualClock(Clock):
    """Reloj determinista: solo cambia cuando alguien lo avanza."""

    def __init__(self, domain: str = "virtual:main", start_us: int = 0):
        self.domain = domain
        self._now = int(start_us)

    def now_us(self) -> int:
        return self._now

    def advance_to(self, t_us: int) -> int:
        t_us = int(t_us)
        if t_us > self._now:
            self._now = t_us
        return self._now

    def advance_by(self, delta_us: int) -> int:
        if delta_us < 0:
            raise ValueError("un reloj no retrocede")
        return self.advance_to(self._now + int(delta_us))


class MonotonicClock(Clock):
    """Reloj real monótono del proceso (microsegundos desde su creación)."""

    def __init__(self, domain: str = "monotonic:local"):
        self.domain = domain
        self._t0 = time.monotonic_ns()

    def now_us(self) -> int:
        return (time.monotonic_ns() - self._t0) // 1000

    def advance_to(self, t_us: int) -> int:  # el tiempo real no se empuja
        return self.now_us()
