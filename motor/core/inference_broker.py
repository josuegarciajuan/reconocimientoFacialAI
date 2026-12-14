"""Broker central de inferencia: frescura, prioridad y backpressure real.

Las cámaras no infieren por su cuenta: entregan `FrameCandidate` a este broker,
que mantiene una cola **acotada y fresca**. La política es "el fotograma más
reciente gana":

- tope global pequeño (`max_items`), dimensionado por cámaras, no por minutos;
- tope por cámara (`max_per_camera`): un evento continuo no puede monopolizar la
  cola;
- caducidad por **edad del fotograma** (`max_frame_age_s`): un candidato que ya
  no representa lo que está pasando se descarta en lugar de procesarse tarde;
- como mucho UNA inferencia en vuelo por cámara: los resultados de una cámara
  no pueden adelantarse entre sí (antes 3 hilos podían terminar fuera de orden).

Ningún descarte es silencioso: cada candidato retirado se notifica a
`on_evict(candidate, reason)` para que el supervisor libere el fotograma fijado
del búfer (sin fugas de memoria) y lo cuente por causa.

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
    # Caducado antes de entrar (o retirado por antigüedad): no merece inferencia.
    STALE = "stale"
    # Entró pero se descartó al reemplazar trabajo menos prioritario/antiguo.
    DROPPED = "dropped"


@dataclasses.dataclass(order=True, slots=True)
class _Queued:
    priority: int
    seq: int
    candidate: FrameCandidate = dataclasses.field(compare=False)
    submitted_at: float = dataclasses.field(default=0.0, compare=False)


class CandidateBroker:
    """Cola acotada, fresca y con una inferencia en vuelo por cámara."""

    def __init__(
        self,
        max_items: int = 64,
        *,
        max_per_camera: int = 2,
        max_frame_age_s: float = 30.0,
        overflow_spool_age_s: float = 10.0,
        dedupe_window_s: float = 300.0,
        max_seen: int = 20000,
        overflow_handler: Callable[[FrameCandidate], None] | None = None,
        on_evict: Callable[[FrameCandidate, str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.max_items = max(1, int(max_items))
        self.max_per_camera = max(1, int(max_per_camera))
        # 0 desactiva la caducidad por edad (solo tests históricos).
        self.max_frame_age_s = max(0.0, float(max_frame_age_s))
        # Al desbordar (todo lo pendiente es más urgente) se guarda un paquete
        # durable SOLO si el fotograma aún es reciente; un frame de hace minutos
        # no merece un paquete que nadie va a consumir.
        self.overflow_spool_age_s = max(0.0, float(overflow_spool_age_s))
        self.dedupe_window_s = max(1.0, float(dedupe_window_s))
        self.max_seen = max(100, int(max_seen))
        self.overflow_handler = overflow_handler
        self.on_evict = on_evict
        self.clock = clock

        self._lock = threading.Lock()
        self._heap: list[_Queued] = []
        self._seq = 0
        self._inflight: set[str] = set()
        self._inflight_cameras: set[str] = set()
        self._seen: dict[str, float] = {}
        self._seen_order: "collections.deque[str]" = collections.deque()
        self._last_done: dict[str, int] = {}

        self.accepted = 0
        self.duplicates = 0
        self.overflows = 0
        self.completed = 0
        # Descartes con causa: caducados por edad y reemplazados por capacidad.
        self.dropped_stale = 0
        self.dropped_replaced = 0
        # El candidato nuevo era menos importante que todo lo pendiente.
        self.dropped_worse = 0
        # Rechazado para no vaciar de candidatos otro evento/pase pendiente.
        self.dropped_protected = 0
        self.last_pop_wait_s = 0.0

    # -- frescura -------------------------------------------------------

    def frame_age_s(self, candidate: FrameCandidate,
                    now: float | None = None) -> float:
        """Edad del fotograma (desde su captura), no de su encolado."""
        now = self.clock() if now is None else float(now)
        try:
            ts = float(candidate.frame_ts or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if ts <= 0.0:
            return 0.0
        return max(0.0, now - ts)

    def _is_stale(self, candidate: FrameCandidate, now: float) -> bool:
        if self.max_frame_age_s <= 0.0:
            return False
        return self.frame_age_s(candidate, now) > self.max_frame_age_s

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

    def _remove_locked(self, item: _Queued) -> bool:
        try:
            self._heap.remove(item)
        except ValueError:
            return False
        heapq.heapify(self._heap)
        return True

    def _prune_locked(self, now: float) -> list[tuple[FrameCandidate, str]]:
        """Retira de la cola los candidatos caducados (fuera del lock, se notifican)."""
        out: list[tuple[FrameCandidate, str]] = []
        if self.max_frame_age_s <= 0.0:
            return out
        for item in list(self._heap):
            if self._is_stale(item.candidate, now):
                if self._remove_locked(item):
                    self.dropped_stale += 1
                    out.append((item.candidate, "stale"))
        return out

    @staticmethod
    def _sole_of_other_event(pool: list[_Queued], item: _Queued,
                             new: FrameCandidate) -> bool:
        """¿Es el único candidato pendiente de su evento (y de otro evento)?

        Un pase no puede quedarse sin ningún fotograma por culpa de la llegada
        de otro pase distinto. Si el nuevo candidato pertenece al MISMO evento
        sí se admite reemplazar al antiguo (la evidencia del pase sigue viva y
        suele ser más reciente). Si el evento solo tiene este candidato y el
        nuevo es de otro paso, se protege.
        """
        ev = str(item.candidate.event_id or "")
        if not ev or ev == str(new.event_id or ""):
            return False
        return sum(1 for it in pool
                   if str(it.candidate.event_id or "") == ev) <= 1

    @classmethod
    def _victim(cls, pool: list[_Queued],
                new: FrameCandidate) -> _Queued | None:
        """Elige qué trabajo pendiente puede reemplazar al nuevo.

        Solo se reemplaza trabajo de igual o menor urgencia (`priority` mayor o
        igual) y siempre el más antiguo: un `ALARM`/`NEW_EVENT` pendiente nunca
        cae por una simple mejora de calidad. Tampoco cae el único candidato
        pendiente de otro evento: eso perdería el pase entero.
        """
        candidates = [it for it in pool
                      if int(it.candidate.priority) >= int(new.priority)
                      and not cls._sole_of_other_event(pool, it, new)]
        if not candidates:
            return None
        return min(candidates, key=lambda it: (it.submitted_at, it.seq))

    def submit(self, candidate: FrameCandidate) -> SubmitResult:
        now = self.clock()
        evictions: list[tuple[FrameCandidate, str]] = []

        if self._is_stale(candidate, now):
            # El llamador (supervisor) libera el fotograma: no se notifica aquí
            # para no liberarlo dos veces.
            with self._lock:
                self.dropped_stale += 1
            return SubmitResult.STALE

        result = SubmitResult.ACCEPTED
        with self._lock:
            evictions.extend(self._prune_locked(now))
            if self._is_duplicate(candidate.candidate_id, now):
                self.duplicates += 1
                result = SubmitResult.DUPLICATE
            else:
                cam = str(candidate.camera_id)
                same_cam = [it for it in self._heap
                            if str(it.candidate.camera_id) == cam]
                if len(same_cam) >= self.max_per_camera:
                    victim = self._victim(same_cam, candidate)
                    if victim is None:
                        # Lo pendiente es más urgente o es el único candidato de
                        # otro evento: se descarta el nuevo (el supervisor libera
                        # su fotograma).
                        if any(self._sole_of_other_event(same_cam, it, candidate)
                               and int(it.candidate.priority) >= int(candidate.priority)
                               for it in same_cam):
                            self.dropped_protected += 1
                        else:
                            self.dropped_worse += 1
                        result = SubmitResult.DROPPED
                    else:
                        self._remove_locked(victim)
                        self.dropped_replaced += 1
                        evictions.append((victim.candidate, "replaced"))

                if result is SubmitResult.ACCEPTED:
                    if len(self._heap) >= self.max_items:
                        victim = self._victim(self._heap, candidate)
                        if victim is None:
                            result = SubmitResult.FULL
                        else:
                            self._remove_locked(victim)
                            self.dropped_replaced += 1
                            evictions.append((victim.candidate, "replaced"))

                if result is SubmitResult.ACCEPTED:
                    self._seq += 1
                    heapq.heappush(self._heap, _Queued(
                        candidate.priority, self._seq, candidate, now))
                    self._remember(candidate.candidate_id, now)
                    self.accepted += 1

        self._notify(evictions)
        if result is SubmitResult.FULL:
            too_old = (self.overflow_spool_age_s > 0.0
                       and self.frame_age_s(candidate, now) > self.overflow_spool_age_s)
            if too_old:
                # Un frame de hace minutos no merece un paquete durable: el
                # llamador libera el fotograma y se cuenta como caducado.
                with self._lock:
                    self.dropped_stale += 1
                result = SubmitResult.STALE
            else:
                with self._lock:
                    self.overflows += 1
                if self.overflow_handler is not None:
                    self.overflow_handler(candidate)
        return result

    def _notify(self, items: list[tuple[FrameCandidate, str]]) -> None:
        if not items or self.on_evict is None:
            return
        for candidate, reason in items:
            try:
                self.on_evict(candidate, reason)
            except Exception:  # noqa: BLE001 — una métrica nunca rompe el flujo
                pass

    # -- consumo --------------------------------------------------------

    def pop_with_meta(self) -> tuple[FrameCandidate | None, float]:
        """Saca el mejor candidato cuya cámara no tenga ya una inferencia en vuelo.

        Devuelve ``(candidate, espera_en_cola_s)``. Si todas las cámaras con
        trabajo están ocupadas devuelve ``(None, 0)`` y el worker espera: es
        preferible a procesar dos fotogramas de la misma cámara en paralelo
        (resultados fuera de orden y picos de CPU).
        """
        now = self.clock()
        evictions: list[tuple[FrameCandidate, str]] = []
        picked: _Queued | None = None
        with self._lock:
            evictions.extend(self._prune_locked(now))
            for item in sorted(self._heap):
                cam = str(item.candidate.camera_id)
                if cam in self._inflight_cameras:
                    continue
                if self._remove_locked(item):
                    self._inflight.add(item.candidate.candidate_id)
                    self._inflight_cameras.add(cam)
                    picked = item
                break
        self._notify(evictions)
        if picked is None:
            self.last_pop_wait_s = 0.0
            return None, 0.0
        self.last_pop_wait_s = max(0.0, now - float(picked.submitted_at or now))
        return picked.candidate, self.last_pop_wait_s

    def pop(self) -> FrameCandidate | None:
        candidate, _wait = self.pop_with_meta()
        return candidate

    def complete(self, candidate: FrameCandidate | str) -> None:
        cid = candidate if isinstance(candidate, str) else candidate.candidate_id
        with self._lock:
            self._inflight.discard(cid)
            if not isinstance(candidate, str):
                cam = str(candidate.camera_id)
                self._inflight_cameras.discard(cam)
                try:
                    idx = int(candidate.frame_idx)
                except (TypeError, ValueError):
                    idx = 0
                self._last_done[cam] = max(self._last_done.get(cam, idx), idx)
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
            self._inflight_cameras.discard(str(candidate.camera_id))
            self._seq += 1
            heapq.heappush(self._heap, _Queued(prio, self._seq, candidate, self.clock()))

    # -- estado ---------------------------------------------------------

    def pending(self) -> int:
        return len(self._heap)

    def in_flight(self) -> int:
        return len(self._inflight)

    def last_done_frame_idx(self, camera_id: str) -> int | None:
        return self._last_done.get(str(camera_id))

    def oldest_pending_age_s(self, now: float | None = None) -> float:
        """Tiempo desde que el candidato más antiguo entró en la cola."""
        now = self.clock() if now is None else float(now)
        oldest = 0.0
        with self._lock:
            for item in self._heap:
                ts = float(item.submitted_at or 0.0)
                if ts > 0:
                    oldest = max(oldest, now - ts)
        return oldest

    def oldest_frame_age_s(self, now: float | None = None) -> float:
        """Edad del fotograma más antiguo pendiente (lo que de verdad importa)."""
        now = self.clock() if now is None else float(now)
        oldest = 0.0
        with self._lock:
            for item in self._heap:
                oldest = max(oldest, self.frame_age_s(item.candidate, now))
        return oldest

    def pending_by_camera(self) -> dict[str, int]:
        out: dict[str, int] = {}
        with self._lock:
            for item in self._heap:
                cam = str(item.candidate.camera_id)
                out[cam] = out.get(cam, 0) + 1
        return out

    def stats(self) -> dict[str, float | int | bool | dict]:
        with self._lock:
            pending = len(self._heap)
            in_flight = len(self._inflight)
            saturated = pending >= self.max_items
            by_cam: dict[str, int] = {}
            for item in self._heap:
                cam = str(item.candidate.camera_id)
                by_cam[cam] = by_cam.get(cam, 0) + 1
        return {
            "pending": pending,
            "in_flight": in_flight,
            "in_flight_cameras": len(self._inflight_cameras),
            "max_items": self.max_items,
            "max_per_camera": self.max_per_camera,
            "max_frame_age_s": self.max_frame_age_s,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "overflows": self.overflows,
            "completed": self.completed,
            "dropped_stale": self.dropped_stale,
            "dropped_replaced": self.dropped_replaced,
            "dropped_worse": self.dropped_worse,
            "dropped_protected": self.dropped_protected,
            "saturated": saturated,
            "oldest_pending_s": round(self.oldest_pending_age_s(), 2),
            "oldest_frame_age_s": round(self.oldest_frame_age_s(), 2),
            "pending_by_camera": by_cam,
        }

    def clear(self) -> None:
        with self._lock:
            self._heap.clear()
            self._inflight.clear()
            self._inflight_cameras.clear()
