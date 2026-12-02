"""Broker central de inferencia: prioridad, deduplicación y backpressure.

Las cámaras no infieren por su cuenta: entregan `FrameCandidate` a este broker,
que mantiene una cola acotada y ordenada. Si la cola se llena, no se pierde el
evento: se invoca el manejador de desbordamiento para persistirlo en el spool y
se avisa al productor con `SubmitResult.FULL`.

Módulo puro (sin modelos ni OpenCV): testeable en aislamiento.
"""
from __future__ import annotations

import collections
import dataclasses
import enum
import heapq
import threading
import time
from typing import Callable

from motor.core.pipeline_contracts import FrameCandidate


class SubmitResult(str, enum.Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    FULL = "full"


@dataclasses.dataclass(order=True, slots=True)
class _Queued:
    priority: int
    seq: int
    candidate: FrameCandidate = dataclasses.field(compare=False)
    submitted_at: float = dataclasses.field(default=0.0, compare=False)


class CandidateBroker:
    """Cola de prioridad acotada con deduplicación y seguimiento de vuelo."""

    def __init__(
        self,
        max_items: int = 2000,
        *,
        dedupe_window_s: float = 300.0,
        max_seen: int = 20000,
        overflow_handler: Callable[[FrameCandidate], None] | None = None,
    ):
        self.max_items = max(1, int(max_items))
        self.dedupe_window_s = max(1.0, float(dedupe_window_s))
        self.max_seen = max(100, int(max_seen))
        self.overflow_handler = overflow_handler

        self._lock = threading.Lock()
        self._heap: list[_Queued] = []
        self._seq = 0
        self._inflight: set[str] = set()
        self._seen: dict[str, float] = {}
        self._seen_order: "collections.deque[str]" = collections.deque()
        self.accepted = 0
        self.duplicates = 0
        self.overflows = 0
        self.completed = 0

    # -- ingreso --------------------------------------------------------

    def _remember(self, candidate_id: str, now: float) -> None:
        self._seen[candidate_id] = now
        self._seen_order.append(candidate_id)
        while len(self._seen_order) > self.max_seen:
            old = self._seen_order.popleft()
            self._seen.pop(old, None)

    def _is_duplicate(self, candidate_id: str, now: float) -> bool:
        ts = self._seen.get(candidate_id)
        if ts is None:
            return False
        return (now - ts) <= self.dedupe_window_s

    def submit(self, candidate: FrameCandidate) -> SubmitResult:
        now = time.time()
        with self._lock:
            if self._is_duplicate(candidate.candidate_id, now):
                self.duplicates += 1
                return SubmitResult.DUPLICATE
            if len(self._heap) >= self.max_items:
                self.overflows += 1
                full = True
            else:
                self._seq += 1
                heapq.heappush(self._heap, _Queued(candidate.priority, self._seq,
                                                   candidate, now))
                self._remember(candidate.candidate_id, now)
                self.accepted += 1
                full = False
        if full:
            if self.overflow_handler is not None:
                self.overflow_handler(candidate)
            return SubmitResult.FULL
        return SubmitResult.ACCEPTED

    # -- consumo --------------------------------------------------------

    def pop(self) -> FrameCandidate | None:
        with self._lock:
            while self._heap:
                item = heapq.heappop(self._heap)
                cid = item.candidate.candidate_id
                if cid in self._inflight:
                    continue
                self._inflight.add(cid)
                return item.candidate
            return None

    def complete(self, candidate: FrameCandidate | str) -> None:
        cid = candidate if isinstance(candidate, str) else candidate.candidate_id
        with self._lock:
            self._inflight.discard(cid)
            # Si aún estaba en la cola (p. ej. modo sombra sin consumidor), se quita.
            if any(item.candidate.candidate_id == cid for item in self._heap):
                self._heap = [it for it in self._heap
                              if it.candidate.candidate_id != cid]
                heapq.heapify(self._heap)
            self.completed += 1

    def requeue(self, candidate: FrameCandidate, *, priority: int | None = None) -> None:
        """Devuelve un candidato fallido a la cola (sin romper la deduplicación)."""
        cid = candidate.candidate_id
        prio = candidate.priority if priority is None else int(priority)
        with self._lock:
            self._inflight.discard(cid)
            self._seq += 1
            heapq.heappush(self._heap, _Queued(prio, self._seq, candidate, time.time()))

    # -- estado ---------------------------------------------------------

    def pending(self) -> int:
        return len(self._heap)

    def oldest_pending_age_s(self, now: float | None = None) -> float:
        """Antigüedad del candidato más antiguo en cola (0 si está vacía)."""
        now = time.time() if now is None else float(now)
        oldest = 0.0
        with self._lock:
            for item in self._heap:
                ts = float(item.submitted_at or 0.0)
                if ts > 0:
                    age = now - ts
                    if age > oldest:
                        oldest = age
        return oldest

    def in_flight(self) -> int:
        return len(self._inflight)

    def stats(self) -> dict[str, float | int | bool]:
        return {
            "pending": len(self._heap),
            "in_flight": len(self._inflight),
            "max_items": self.max_items,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "overflows": self.overflows,
            "completed": self.completed,
            "saturated": len(self._heap) >= self.max_items,
            "oldest_pending_s": round(self.oldest_pending_age_s(), 2),
        }

    def clear(self) -> None:
        with self._lock:
            self._heap.clear()
            self._inflight.clear()
