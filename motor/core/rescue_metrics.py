"""Contadores del embudo de rescate multiframe (V3/F11B).

Mantiene las invariantes de contabilidad exacta del contrato F11A §6:

- En el encolado: ``considered == Σ skipped + queued``.
- Al terminar: ``queued == started == matched + rejected + deferred``.
- ``rejected`` está particionado por causa y ``skipped`` por causa de salida.
- No hay returns silenciosos: cada petición considerada termina en
  ``skipped[causa]`` o ``queued``, y cada trabajo iniciado termina en
  ``matched``, ``rejected[causa]`` o ``deferred``.

Es una clase thread-safe (lock interno) sin hilos propios ni estado global.
"""
from __future__ import annotations

import threading

from motor.core.rescue_policy import REJECTED_CAUSES, SKIPPED_CAUSES


class RescueMetrics:
    """Embudo de rescate con invariantes verificables."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.considered = 0
        self.queued = 0
        self.started = 0
        self.done = 0
        self.matched = 0
        self.improved = 0
        self.not_improved = 0
        self.deferred = 0
        self.breaker_trips = 0
        self.retries = 0
        self.skipped: dict[str, int] = {k: 0 for k in SKIPPED_CAUSES}
        self.rejected: dict[str, int] = {k: 0 for k in REJECTED_CAUSES}
        self.deferred_causes: dict[str, int] = {}
        self.last_skip: str = ""
        self.last_rejected: str = ""

    # -- entradas / salidas del embudo ----------------------------------

    def skip(self, cause: str) -> None:
        """Registra una petición considerada que no se encola."""
        cause = str(cause or "unknown")
        with self._lock:
            self.considered += 1
            self.skipped[cause] = int(self.skipped.get(cause, 0)) + 1
            self.last_skip = cause

    # Alias explícito usado por tests/worker.
    record_skip = skip

    def enqueue(self) -> None:
        """Registra una petición considerada y encolada."""
        with self._lock:
            self.considered += 1
            self.queued += 1

    record_queued = enqueue

    def start(self, *, already_started: bool = False) -> None:
        """Registra el arranque de un trabajo encolado (solo la 1ª vez)."""
        if already_started:
            return
        with self._lock:
            self.started += 1

    def finish_matched(self, *, improved: bool | None = None,
                       original_score: float | None = None,
                       rescue_score: float | None = None) -> None:
        with self._lock:
            self.matched += 1
            if improved is True:
                self.improved += 1
            elif improved is False:
                self.not_improved += 1
            self.done += 1

    def finish_rejected(self, cause: str) -> None:
        cause = str(cause or "exception")
        with self._lock:
            self.rejected[cause] = int(self.rejected.get(cause, 0)) + 1
            self.last_rejected = cause
            self.done += 1

    def finish_deferred(self, cause: str = "") -> None:
        with self._lock:
            self.deferred += 1
            if cause:
                self.deferred_causes[cause] = int(
                    self.deferred_causes.get(cause, 0)) + 1
            self.done += 1

    def breaker_trip(self) -> None:
        with self._lock:
            self.breaker_trips += 1

    def retry(self) -> None:
        with self._lock:
            self.retries += 1

    # -- consultas -------------------------------------------------------

    def total_rejected(self) -> int:
        with self._lock:
            return int(sum(self.rejected.values()))

    def invariants(self) -> dict:
        with self._lock:
            skipped_total = sum(int(v) for v in self.skipped.values())
            rejected_total = sum(int(v) for v in self.rejected.values())
            considered_ok = (self.considered
                             == skipped_total + self.queued)
            started_ok = self.started <= self.queued
            done_ok = (self.done
                       == self.matched + rejected_total + self.deferred)
            terminal_ok = self.done <= self.started
            complete_ok = self.done == self.started
            return {
                "considered_ok": bool(considered_ok),
                "started_ok": bool(started_ok),
                "done_ok": bool(done_ok),
                "terminal_ok": bool(terminal_ok),
                "complete_ok": bool(complete_ok),
                "ok": bool(considered_ok and started_ok and done_ok
                           and terminal_ok),
            }

    def funnel(self) -> dict:
        with self._lock:
            skipped = {k: int(v) for k, v in self.skipped.items()}
            rejected = {k: int(v) for k, v in self.rejected.items()}
            invariants = self.invariants()
            return {
                "considered": self.considered,
                "skipped": skipped,
                "queued": self.queued,
                "eligible": self.queued,
                "pending": max(0, self.queued - self.started),
                "started": self.started,
                "done": self.done,
                "matched": self.matched,
                "improved": self.improved,
                "not_improved": self.not_improved,
                "rejected": rejected,
                "deferred": self.deferred,
                "breaker_trips": self.breaker_trips,
                "retries": self.retries,
                "invariants": invariants,
            }

    def stats(self) -> dict:
        """Contadores planos + embudo, listos para ``inference.rescue``."""
        with self._lock:
            skipped = {k: int(v) for k, v in self.skipped.items()}
            rejected = {k: int(v) for k, v in self.rejected.items()}
            funnel = self.funnel()
            return {
                "considered": self.considered,
                "skipped": skipped,
                "queued": self.queued,
                "eligible": self.queued,
                "started": self.started,
                "done": self.done,
                "matched": self.matched,
                "improved": self.improved,
                "not_improved": self.not_improved,
                "rejected": rejected,
                "rejected_total": int(sum(rejected.values())),
                "deferred": self.deferred,
                "deferred_causes": dict(self.deferred_causes),
                "breaker_trips": self.breaker_trips,
                "retries": self.retries,
                "last_skip": self.last_skip,
                "last_rejected": self.last_rejected,
                "funnel": funnel,
            }

    snapshot = stats
    as_dict = stats
