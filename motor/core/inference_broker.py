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
import os
import threading
import time
from typing import Callable

from motor.core.pipeline_contracts import (CandidatePriority, FrameCandidate)


def broker_priority_v2_enabled() -> bool:
    """Flag de activación del broker V2 (`RF_BROKER_PRIORITY_V2`, off por defecto).

    ``os.environ`` (systemd/EnvironmentFile) > ``.env`` > default seguro (0).
    """
    raw = os.environ.get("RF_BROKER_PRIORITY_V2")
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get("RF_BROKER_PRIORITY_V2")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


#: Factores de caducidad por prioridad V2 (<=1: nunca alarga la antigüedad).
TTL_FACTOR_V2 = {0: 1.0, 1: 1.0, 2: 0.9, 3: 0.75, 4: 0.5, 5: 0.25}

#: Motivos de prioridad V2 (nueva escala 0-5).
PRIORIDAD_V2 = {
    "primera_evidencia": 0,
    "persona_sin_rostro": 1,
    "original_mayor_calidad": 2,
    "segundo_seguimiento": 3,
    "mejora_estetica": 4,
    "reprocesamiento_historico": 5,
}


class SubmitResult(str, enum.Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    FULL = "full"
    # Caducado antes de entrar (o retirado por antigüedad): no merece inferencia.
    STALE = "stale"
    # Entró pero se descartó al reemplazar trabajo menos prioritario/antiguo.
    DROPPED = "dropped"


class AttemptResult(str, enum.Enum):
    """Resultado explícito de un intento de inferencia (V4/S02).

    Solo ``detector_ok_faces`` y ``detector_ok_empty`` son **inferencia real**
    (M2: el detector devolvió correctamente su resultado, aunque esté vacío).
    El resto son liberaciones administrativas/errores que no cuentan como
    inferencia aunque se hayan consumido recursos de la cola.
    """

    DETECTOR_OK_FACES = "detector_ok_faces"
    DETECTOR_OK_EMPTY = "detector_ok_empty"
    STALE = "stale"
    OUT_OF_ORDER = "out_of_order"
    MISSING_FRAME = "missing_frame"
    DECODE_ERROR = "decode_error"
    DETECTOR_ERROR = "detector_error"
    SHADOW = "shadow"
    REJECTED = "rejected"
    POST_FAILURE = "post_failure"
    UNKNOWN = "unknown"


#: Resultados que cuentan como inferencia real (M2).
REAL_INFERENCE_RESULTS = (
    AttemptResult.DETECTOR_OK_FACES,
    AttemptResult.DETECTOR_OK_EMPTY,
)


def normalize_attempt_result(result) -> AttemptResult | None:
    """Normaliza ``AttemptResult | str | None``; ``None``/desconocido -> UNKNOWN."""
    if result is None:
        return None
    if isinstance(result, AttemptResult):
        return result
    try:
        return AttemptResult(str(result).strip().lower())
    except (ValueError, TypeError):
        return AttemptResult.UNKNOWN


@dataclasses.dataclass(order=True, slots=True)
class _Queued:
    priority: int
    seq: int
    candidate: FrameCandidate = dataclasses.field(compare=False)
    submitted_at: float = dataclasses.field(default=0.0, compare=False)
    is_first: bool = dataclasses.field(default=False, compare=False)
    priority_v2: int | None = dataclasses.field(default=None, compare=False)
    track_key: str = dataclasses.field(default="", compare=False)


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
        priority_v2: bool | None = None,
        deferred_handler: Callable[[FrameCandidate, str], None] | None = None,
        deferred_max: int = 512,
        deferred_bytes: int = 64 * 1024,
        presupuesto=None,
        owner_id: str | None = None,
        deferred_max_age_s: float = 600.0,
        near_duplicate_s: float = 0.05,
        max_skips_por_camara: int = 16,
        ttl_factores: dict[int, float] | None = None,
        frame_reader: Callable[[FrameCandidate], bytes | None] | None = None,
        deferred_wakeup: threading.Event | None = None,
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

        # --- V3/F3: broker de prioridades 0-5 + cola diferida --------------
        self.priority_v2 = (broker_priority_v2_enabled()
                            if priority_v2 is None else bool(priority_v2))
        self.deferred_handler = deferred_handler
        self.deferred_max = max(1, int(deferred_max or 512))
        # `deferred_bytes` queda como reserva de compatibilidad cuando NO hay
        # `frame_reader`/payload real (tests antiguos). Con payload real se
        # presupuesta siempre ``len(payload)`` (V4/S04: medir bytes reales).
        self.deferred_bytes = max(0, int(deferred_bytes or 0))
        self.frame_reader = frame_reader
        self.deferred_wakeup = deferred_wakeup or threading.Event()
        self.presupuesto = presupuesto
        self.owner_id = owner_id or f"broker:{os.getpid()}"
        self.deferred_max_age_s = max(0.0, float(deferred_max_age_s or 0.0))
        self.near_duplicate_s = max(0.0, float(near_duplicate_s or 0.0))
        self.max_skips_por_camara = max(1, int(max_skips_por_camara or 16))
        self.ttl_factores = dict(TTL_FACTOR_V2)
        if ttl_factores:
            self.ttl_factores.update({int(k): float(v) for k, v in
                                      ttl_factores.items() if float(v) <= 1.0})
        self.first_candidate_created = 0
        self.first_candidate_processed = 0
        self.first_candidate_expired = 0
        self.first_candidate_deferred = 0
        self.first_candidate_replaced = 0
        self.improvement_replaced = 0
        self.improvement_dropped = 0
        self.camera_starvation = 0
        self.event_without_inference = 0
        self.deferred_rejected = 0
        self.deferred_budget_denied = 0
        self.drop_reasons: collections.Counter = collections.Counter()
        self.eviction_reasons: collections.Counter = collections.Counter()
        # V4/S02: resultado explícito de cada intento consumido del broker.
        self.attempts: collections.Counter = collections.Counter()
        self.attempts_unknown = 0
        self.inferences_real = 0
        self.post_failures = 0
        self.duplicate_completions = 0
        self.first_candidate_not_processed = 0
        self.event_terminal_outcomes: collections.Counter = collections.Counter()
        self.event_lost_by_attempt: collections.Counter = collections.Counter()
        self._event_attempts: dict[str, collections.Counter] = {}
        self._event_finalized: set[str] = set()
        self._event_first: dict[str, str] = {}
        self._first_ids: dict[str, str] = {}
        self._event_active: dict[str, int] = {}
        self._event_processed: set[str] = set()
        self._event_deferred: set[str] = set()
        self._event_lost: set[str] = set()
        self._event_created: set[str] = set()
        self._improvement_by_track: dict[str, _Queued] = {}
        self._served_camera: collections.Counter = collections.Counter()
        self._skips_camera: dict[str, int] = {}
        self._deferred: collections.deque = collections.deque()
        self._deferred_reserved: dict[str, tuple[str, int]] = {}
        # V4/S04: propiedad y ciclo de vida de la cola diferida.
        self._deferred_ids: set[str] = set()
        self._deferred_inflight: dict[str, str] = {}
        self._deferred_completed_ids: collections.deque = collections.deque()
        self._deferred_completed_set: set[str] = set()
        self._closed = False
        self.deferred_consumed = 0
        self.deferred_completed_real = 0
        self.deferred_completed_failed = 0
        self.deferred_expired = 0
        self.deferred_discarded_resolved = 0
        self.deferred_interrupted = 0
        self.deferred_duplicate_completions = 0
        self.deferred_bytes_queued = 0
        self._cid_meta: dict[str, dict] = {}
        self._pending_defer: list[tuple[FrameCandidate, str]] = []
        self._pending_events_deferred: list[str] = []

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

    # -- V3/F3: broker de prioridades 0-5 ------------------------------

    def _track_key_v2(self, candidate: FrameCandidate) -> str:
        cam = str(candidate.camera_id)
        ev = str(candidate.event_id or "")
        return f"{cam}:{ev}" if ev else f"{cam}:{candidate.candidate_id}"

    def _priority_v2(self, candidate: FrameCandidate) -> int:
        """Prioridad V2 (0-5) del candidato."""
        src = str(getattr(candidate, "source", "") or "").lower()
        reasons = tuple(str(r).lower()
                        for r in (getattr(candidate, "reasons", ()) or ()))
        if src in ("reprocesa", "reproceso", "historico", "historical",
                   "reprocess") or any(
                "histor" in r or "reproces" in r for r in reasons):
            return 5
        if any("sin_rostro" in r or "recuper" in r for r in reasons) or \
                src in ("recovery", "recuperacion", "recuperar"):
            return 1
        if src == "hq" or any("hq" in r or "mejor_calidad" in r
                              or "original" in r for r in reasons):
            return 2
        try:
            p = int(getattr(candidate, "priority", 4) or 0)
        except (TypeError, ValueError):
            p = 4
        return max(0, min(5, p))

    @staticmethod
    def _is_first_eligible_v2(candidate: FrameCandidate, event_id: str,
                              events_first: dict) -> bool:
        if not event_id or event_id in events_first:
            return False
        src = str(getattr(candidate, "source", "") or "").lower()
        reasons = tuple(str(r).lower()
                        for r in (getattr(candidate, "reasons", ()) or ()))
        if src in ("hq", "reprocesa", "reproceso", "historico",
                   "historical", "reprocess", "recovery"):
            return False
        return not any("hq" in r or "histor" in r or "reproces" in r
                       for r in reasons)

    def _effective_max_age_v2(self, candidate: FrameCandidate,
                              prioridad: int) -> float:
        if self.max_frame_age_s <= 0.0:
            return 0.0
        factor = self.ttl_factores.get(int(prioridad), 1.0)
        factor = min(1.0, max(0.0, float(factor)))
        return self.max_frame_age_s * factor

    def _is_stale_v2(self, candidate: FrameCandidate, prioridad: int,
                     now: float) -> bool:
        max_age = self._effective_max_age_v2(candidate, prioridad)
        if max_age <= 0.0:
            return False
        return self.frame_age_s(candidate, now) > max_age

    def _mark_drop_locked(self, reason: str) -> None:
        self.drop_reasons[reason] += 1

    def _item_by_cid_locked(self, cid: str | None) -> _Queued | None:
        if not cid:
            return None
        for it in self._heap:
            if it.candidate.candidate_id == cid:
                return it
        return None

    def _dec_active_locked(self, event_id: str) -> None:
        if not event_id:
            return
        self._event_active[event_id] = max(
            0, self._event_active.get(event_id, 0) - 1)

    def _update_lost_locked(self, event_id: str) -> None:
        if (not event_id or event_id not in self._event_created
                or event_id in self._event_processed
                or event_id in self._event_deferred
                or event_id in self._event_lost):
            return
        if self._event_active.get(event_id, 0) <= 0:
            self._event_lost.add(event_id)
            self.event_without_inference += 1
            self._maybe_finalize_event_locked(event_id)

    def _record_attempt_locked(self, event_id: str, result: AttemptResult | None,
                               post_failure: bool = False) -> bool:
        """Registra el resultado de un intento y devuelve si es inferencia real."""
        if result is None:
            self.attempts_unknown += 1
            return False
        key = result.value
        self.attempts[key] += 1
        if post_failure:
            self.post_failures += 1
        real = result in REAL_INFERENCE_RESULTS
        if real:
            self.inferences_real += 1
        if event_id:
            self._event_attempts.setdefault(event_id, collections.Counter())[
                key] += 1
        return real

    def _maybe_finalize_event_locked(self, event_id: str) -> None:
        """Cierra la cohorte de un evento cuando ya no tiene activos ni pendientes."""
        if not event_id or event_id in self._event_finalized:
            return
        if self._event_active.get(event_id, 0) > 0:
            return
        if (event_id in self._event_created
                and event_id not in self._event_processed
                and event_id not in self._event_deferred
                and event_id not in self._event_lost):
            self._update_lost_locked(event_id)
            if event_id not in self._event_lost:
                return
        if event_id in self._event_deferred and event_id not in self._event_processed:
            return
        if event_id in self._event_processed:
            self._event_finalized.add(event_id)
            self.event_terminal_outcomes["con_inferencia_real"] += 1
            self._event_attempts.pop(event_id, None)
        elif event_id in self._event_lost:
            self._event_finalized.add(event_id)
            self.event_terminal_outcomes["perdido_sin_inferencia"] += 1
            att = self._event_attempts.pop(event_id, None)
            if att:
                for k, v in att.items():
                    self.event_lost_by_attempt[k] += int(v)

    def _unregister_item_locked(self, item: _Queued) -> None:
        if item.track_key and self._improvement_by_track.get(
                item.track_key) is item:
            self._improvement_by_track.pop(item.track_key, None)

    def _victim_v2_locked(self, pool: list[_Queued],
                          new_prioridad: int) -> _Queued | None:
        """Víctima V2: nunca un primer candidato protegido."""
        candidatos = [it for it in pool
                      if not it.is_first
                      and int(it.priority_v2 if it.priority_v2 is not None
                              else it.priority) >= int(new_prioridad)]
        if not candidatos:
            return None
        return min(candidatos, key=lambda it: (
            -int(it.priority_v2 if it.priority_v2 is not None
                 else it.priority), it.submitted_at, it.seq))

    def _make_room_v2_locked(self, cam: str, new_prio: int, evictions: list) -> bool:
        same_cam = [it for it in self._heap
                    if str(it.candidate.camera_id) == cam]
        if len(same_cam) >= self.max_per_camera:
            victim = self._victim_v2_locked(same_cam, new_prio)
            if victim is None:
                return False
            ev = str(victim.candidate.event_id or "")
            self._remove_locked(victim)
            self._unregister_item_locked(victim)
            self.dropped_replaced += 1
            self.eviction_reasons["replaced"] += 1
            evictions.append((victim.candidate, "replaced"))
            self._dec_active_locked(ev)
        if len(self._heap) >= self.max_items:
            victim = self._victim_v2_locked(self._heap, new_prio)
            if victim is None:
                return False
            ev = str(victim.candidate.event_id or "")
            self._remove_locked(victim)
            self._unregister_item_locked(victim)
            self.dropped_replaced += 1
            self.eviction_reasons["replaced"] += 1
            evictions.append((victim.candidate, "replaced"))
            self._dec_active_locked(ev)
        return True

    def _defer_can_accept_locked(self, cid: str) -> bool:
        if self._closed:
            return False
        if cid in self._deferred_ids:
            return False
        return len(self._deferred) < self.deferred_max

    def _release_reservation(self, reserva) -> None:
        """Libera el presupuesto FUERA del lock del broker (puede hacer I/O)."""
        if reserva is None or self.presupuesto is None:
            return
        owner, cantidad = reserva
        try:
            self.presupuesto.liberar(owner, "deferred", cantidad)
        except Exception:  # noqa: BLE001
            pass

    def _transfer_deferred(self, candidate: FrameCandidate, reason: str,
                           event_id: str, now: float) -> bool:
        """Transfiere un primer candidato a la cola diferida (V4/S04).

        Contrato de propiedad (productor -> cola -> consumidor -> liberación):
        antes de soltar el pin del productor se adquiere una **copia inmutable**
        del JPEG (``bytes``) y se presupuesta su tamaño REAL. La lectura del
        búfer, la reserva de presupuesto y el callback se hacen FUERA del lock;
        la inserción final es atómica frente a expulsión/cierre.
        """
        cid = candidate.candidate_id
        with self._lock:
            if not self._defer_can_accept_locked(cid):
                if self._closed:
                    self.drop_reasons["deferred_closed"] += 1
                elif cid in self._deferred_ids:
                    self.drop_reasons["deferred_duplicate"] += 1
                else:
                    self.drop_reasons["deferred_capacity"] += 1
                self.deferred_rejected += 1
                return False

        # 1) Copia inmutable del JPEG fuera del lock (sin I/O bajo lock).
        payload = None
        if self.frame_reader is not None:
            try:
                raw = self.frame_reader(candidate)
            except Exception:  # noqa: BLE001 — lectura nunca rompe el broker
                raw = None
            if raw:
                # `bytes` es inmutable: conservar la referencia es una copia
                # lógicamente aislada del búfer (que la liberará). Si no es
                # bytes (bytearray/memoryview) se copia de verdad.
                payload = raw if isinstance(raw, bytes) else bytes(raw)
            else:
                with self._lock:
                    self.deferred_rejected += 1
                    self.drop_reasons["deferred_no_frame"] += 1
                return False
            cantidad = len(payload)
            if cantidad <= 0:
                with self._lock:
                    self.deferred_rejected += 1
                    self.drop_reasons["deferred_no_frame"] += 1
                return False
        else:
            # Compatibilidad con llamadores/tests sin lector de fotogramas: se
            # conserva el tamaño configurado como estimación heredada.
            cantidad = self.deferred_bytes

        # 2) Reserva de presupuesto real FUERA del lock (puede tocar disco).
        reserva = None
        if self.presupuesto is not None and cantidad > 0:
            owner = self.owner_id
            try:
                r = self.presupuesto.reservar(owner, "deferred", cantidad)
            except Exception:  # noqa: BLE001 — presupuesto nunca rompe el broker
                r = {"ok": False}
            if not r.get("ok"):
                with self._lock:
                    self.deferred_budget_denied += 1
                    self.drop_reasons["deferred_presupuesto"] += 1
                return False
            reserva = (owner, cantidad)

        # 3) Confirmación atómica bajo lock (capacidad/cierre/duplicado).
        with self._lock:
            if not self._defer_can_accept_locked(cid):
                ok = False
                if self._closed:
                    self.drop_reasons["deferred_closed"] += 1
                elif cid in self._deferred_ids:
                    self.drop_reasons["deferred_duplicate"] += 1
                else:
                    self.drop_reasons["deferred_capacity"] += 1
                self.deferred_rejected += 1
            else:
                entry = {
                    "candidate": candidate,
                    "candidate_id": cid,
                    "event_id": event_id,
                    "camera_id": str(candidate.camera_id),
                    "frame_ts": float(candidate.frame_ts or 0.0),
                    "quality": float(candidate.quality or 0.0),
                    "reason": reason,
                    "queued_at": now,
                    "bytes": cantidad,
                    "payload": payload,
                }
                self._deferred.append(entry)
                self._deferred_ids.add(cid)
                if reserva is not None:
                    self._deferred_reserved[cid] = reserva
                self.deferred_bytes_queued += cantidad
                self.first_candidate_deferred += 1
                if event_id:
                    self._event_deferred.add(event_id)
                ok = True
        if not ok:
            # Cancelar la reserva fuera del lock.
            self._release_reservation(reserva)
            return False

        self.deferred_wakeup.set()
        # Callback fuera del lock (puede ser arbitrario/bloqueante).
        if self.deferred_handler is not None:
            try:
                self.deferred_handler(candidate, reason)
            except Exception:  # noqa: BLE001
                pass
        return True

    def _flush_deferrals(self) -> None:
        pend = self._pending_defer
        self._pending_defer = []
        for candidate, reason in pend:
            now = self.clock()
            ev = str(candidate.event_id or "")
            try:
                self._transfer_deferred(candidate, reason, ev, now)
            except Exception:  # noqa: BLE001 — nunca rompe el flujo
                pass
            with self._lock:
                self._update_lost_locked(ev)

    def _prune_locked(self, now: float) -> list[tuple[FrameCandidate, str]]:
        """Retira de la cola los candidatos caducados (fuera del lock, se notifican)."""
        out: list[tuple[FrameCandidate, str]] = []
        if self.max_frame_age_s <= 0.0:
            return out
        for item in list(self._heap):
            if self.priority_v2:
                prio = int(item.priority_v2 if item.priority_v2 is not None
                           else item.priority)
                stale = self._is_stale_v2(item.candidate, prio, now)
                if stale and self._remove_locked(item):
                    self.dropped_stale += 1
                    reason = "first_expired" if item.is_first else "expired"
                    self.eviction_reasons[reason] += 1
                    ev = str(item.candidate.event_id or "")
                    self._unregister_item_locked(item)
                    self._dec_active_locked(ev)
                    if item.is_first:
                        self.first_candidate_expired += 1
                        self._first_ids.pop(item.candidate.candidate_id, None)
                        self._cid_meta.pop(item.candidate.candidate_id, None)
                        self._pending_defer.append((item.candidate, reason))
                    out.append((item.candidate, reason))
            elif self._is_stale(item.candidate, now):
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

    def _submit_v2(self, candidate: FrameCandidate, now: float) -> SubmitResult:
        ev = str(candidate.event_id or "")
        cam = str(candidate.camera_id)
        evictions: list[tuple[FrameCandidate, str]] = []
        is_first = self._is_first_eligible_v2(candidate, ev, self._event_first)
        prio = 0 if is_first else self._priority_v2(candidate)

        # Caducidad POR PRIORIDAD (nunca alarga el máximo global).
        if self._is_stale_v2(candidate, prio, now):
            with self._lock:
                self.dropped_stale += 1
                self._mark_drop_locked("stale_submit")
                if is_first and ev:
                    self._event_created.add(ev)
                    self._event_first[ev] = candidate.candidate_id
                    self.first_candidate_created += 1
                    self.first_candidate_expired += 1
                    self._pending_defer.append((candidate, "stale_submit"))
            self._flush_deferrals()
            return SubmitResult.STALE

        result = SubmitResult.ACCEPTED
        with self._lock:
            evictions.extend(self._prune_locked(now))
            if self._is_duplicate(candidate.candidate_id, now):
                self.duplicates += 1
                self._mark_drop_locked("duplicate")
                result = SubmitResult.DUPLICATE
            elif is_first:
                self._event_created.add(ev)
                if self._make_room_v2_locked(cam, 0, evictions):
                    self._seq += 1
                    item = _Queued(0, self._seq, candidate, now, True, 0,
                                   self._track_key_v2(candidate))
                    heapq.heappush(self._heap, item)
                    self._remember(candidate.candidate_id, now)
                    self._event_first[ev] = candidate.candidate_id
                    self._first_ids[candidate.candidate_id] = ev
                    self._event_active[ev] = self._event_active.get(ev, 0) + 1
                    self._cid_meta[candidate.candidate_id] = {
                        "event": ev, "camera": cam, "is_first": True,
                        "track": item.track_key}
                    self.first_candidate_created += 1
                    self.accepted += 1
                else:
                    self.first_candidate_created += 1
                    self._event_first[ev] = candidate.candidate_id
                    self._mark_drop_locked("first_no_capacity")
                    self._pending_defer.append((candidate,
                                                "first_no_capacity"))
                    result = SubmitResult.FULL
            else:
                track = self._track_key_v2(candidate)
                drop_reason = ""
                existing = self._improvement_by_track.get(track)
                if existing is not None:
                    ex_c = existing.candidate
                    if (int(ex_c.frame_idx) == int(candidate.frame_idx)
                            or abs(float(ex_c.frame_ts or 0.0)
                                   - float(candidate.frame_ts or 0.0))
                            <= self.near_duplicate_s):
                        drop_reason = "near_duplicate"
                    else:
                        ex_p = int(existing.priority_v2
                                   if existing.priority_v2 is not None
                                   else existing.priority)
                        new_better = (prio < ex_p or (
                            prio == ex_p
                            and float(candidate.quality or 0.0)
                            > float(ex_c.quality or 0.0) + 1e-6))
                        if new_better:
                            ev_old = str(ex_c.event_id or "")
                            self._remove_locked(existing)
                            self._unregister_item_locked(existing)
                            self.improvement_replaced += 1
                            self.eviction_reasons["improvement_replaced"] += 1
                            evictions.append((ex_c, "improvement_replaced"))
                            self._dec_active_locked(ev_old)
                        else:
                            drop_reason = "worse_improvement"
                if drop_reason:
                    self.improvement_dropped += 1
                    self._mark_drop_locked(drop_reason)
                    result = SubmitResult.DROPPED
                else:
                    # Sustituir el primer candidato protegido por otro mejor
                    # del mismo evento SOLO si aún no ha empezado su análisis.
                    first_id = self._event_first.get(ev)
                    first_item = self._item_by_cid_locked(first_id)
                    replaced_first = False
                    if (first_item is not None and first_item.is_first
                            and str(first_item.candidate.candidate_id)
                            not in self._inflight):
                        q_new = float(candidate.quality or 0.0)
                        q_old = float(first_item.candidate.quality or 0.0)
                        if q_new > q_old + 1e-6:
                            self._remove_locked(first_item)
                            self._first_ids.pop(first_id, None)
                            self._cid_meta.pop(first_id, None)
                            self._dec_active_locked(ev)
                            self.first_candidate_replaced += 1
                            self.eviction_reasons[
                                "first_replaced_better"] += 1
                            evictions.append((first_item.candidate,
                                              "first_replaced_better"))
                            self._event_first.pop(ev, None)
                            replaced_first = True
                    if replaced_first:
                        is_first = True
                        prio = 0
                        if not self._make_room_v2_locked(cam, 0, evictions):
                            self._pending_defer.append(
                                (candidate, "first_no_capacity"))
                            self._mark_drop_locked("first_no_capacity")
                            result = SubmitResult.FULL
                        else:
                            self._seq += 1
                            item = _Queued(0, self._seq, candidate, now,
                                           True, 0,
                                           self._track_key_v2(candidate))
                            heapq.heappush(self._heap, item)
                            self._remember(candidate.candidate_id, now)
                            self._event_first[ev] = candidate.candidate_id
                            self._first_ids[candidate.candidate_id] = ev
                            self._event_active[ev] = max(
                                0, self._event_active.get(ev, 0)) + 1
                            self._cid_meta[candidate.candidate_id] = {
                                "event": ev, "camera": cam,
                                "is_first": True, "track": item.track_key}
                            self.accepted += 1
                    elif not self._make_room_v2_locked(cam, prio, evictions):
                        self.improvement_dropped += 1
                        self._mark_drop_locked("capacity_improvement")
                        result = SubmitResult.DROPPED
                    else:
                        self._seq += 1
                        item = _Queued(prio, self._seq, candidate, now,
                                       False, prio,
                                       self._track_key_v2(candidate))
                        heapq.heappush(self._heap, item)
                        self._remember(candidate.candidate_id, now)
                        self._event_active[ev] = self._event_active.get(ev, 0) + 1
                        self._event_created.add(ev)
                        self._improvement_by_track[track] = item
                        self._cid_meta[candidate.candidate_id] = {
                            "event": ev, "camera": cam, "is_first": False,
                            "track": track}
                        self.accepted += 1
        # Primero se asegura la copia del diferido (aún con el pin del
        # productor vivo) y SOLO después se notifican las expulsiones que
        # liberan pines del búfer.
        self._flush_deferrals()
        self._notify(evictions)
        if result is SubmitResult.FULL:
            with self._lock:
                too_old = (self.overflow_spool_age_s > 0.0
                           and self.frame_age_s(candidate, now)
                           > self.overflow_spool_age_s)
                if too_old:
                    self.dropped_stale += 1
                    result = SubmitResult.STALE
                else:
                    self.overflows += 1
            if result is not SubmitResult.STALE and \
                    self.overflow_handler is not None:
                self.overflow_handler(candidate)
        return result

    def submit(self, candidate: FrameCandidate) -> SubmitResult:
        now = self.clock()
        if self.priority_v2:
            return self._submit_v2(candidate, now)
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

        self._flush_deferrals()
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

    def _pick_v2_locked(self, now: float) -> _Queued | None:
        """Reparto justo entre cámaras con prioridades 0-5 (V2).

        - Urgentes (prioridad 0/1) se atienden antes, repartiendo entre cámaras
          por turnos servidos.
        - El resto se reparte por turnos servidos entre cámaras (una cámara con
          el 80 % del trabajo no monopoliza).
        - Guarda de inanición: una cámara con trabajo pendiente no espera más
          de ``max_skips_por_camara`` turnos (`camera_starvation`).
        """
        por_cam: dict[str, tuple[tuple[int, int], _Queued]] = {}
        for it in self._heap:
            cam = str(it.candidate.camera_id)
            if cam in self._inflight_cameras:
                continue
            p = int(it.priority_v2 if it.priority_v2 is not None
                    else it.priority)
            clave = (p, it.seq)
            best = por_cam.get(cam)
            if best is None or clave < best[0]:
                por_cam[cam] = (clave, it)
        if not por_cam:
            return None
        todas = {str(it.candidate.camera_id) for it in self._heap}
        for c in list(self._skips_camera):
            if c not in todas:
                self._skips_camera[c] = 0
        starved = [c for c in por_cam
                   if self._skips_camera.get(c, 0)
                   >= self.max_skips_por_camara]
        if starved:
            self.camera_starvation += 1
            cam = min(starved, key=lambda c: (
                self._served_camera.get(c, 0), por_cam[c][0][0], c))
        else:
            urgentes = [c for c in por_cam if por_cam[c][0][0] <= 1]
            pool = urgentes or list(por_cam)
            cam = min(pool, key=lambda c: (
                self._served_camera.get(c, 0), por_cam[c][0][0], c))
        item = por_cam[cam][1]
        if not self._remove_locked(item):
            return None
        self._inflight.add(item.candidate.candidate_id)
        self._inflight_cameras.add(cam)
        self._served_camera[cam] += 1
        self._skips_camera[cam] = 0
        for c in por_cam:
            if c != cam:
                self._skips_camera[c] = self._skips_camera.get(c, 0) + 1
        if not item.is_first and \
                self._improvement_by_track.get(item.track_key) is item:
            self._improvement_by_track.pop(item.track_key, None)
        return item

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
            if self.priority_v2:
                picked = self._pick_v2_locked(now)
            else:
                for item in sorted(self._heap):
                    cam = str(item.candidate.camera_id)
                    if cam in self._inflight_cameras:
                        continue
                    if self._remove_locked(item):
                        self._inflight.add(item.candidate.candidate_id)
                        self._inflight_cameras.add(cam)
                        picked = item
                    break
        self._flush_deferrals()
        self._notify(evictions)
        if picked is None:
            self.last_pop_wait_s = 0.0
            return None, 0.0
        self.last_pop_wait_s = max(0.0, now - float(picked.submitted_at or now))
        return picked.candidate, self.last_pop_wait_s

    def pop(self) -> FrameCandidate | None:
        candidate, _wait = self.pop_with_meta()
        return candidate

    def complete(self, candidate: FrameCandidate | str, result=None,
                 *, post_failure: bool = False) -> None:
        """Cierra un intento consumido del broker.

        ``result`` es el :class:`AttemptResult` explícito. Compatibilidad: sin
        resultado (``None``/``unknown``) se liberan los recursos y el lock de la
        cámara, pero **no** se contabiliza inferencia ni se marca el evento como
        procesado (V4/S02).
        """
        cid = candidate if isinstance(candidate, str) else candidate.candidate_id
        res = normalize_attempt_result(result)
        with self._lock:
            already_done = (cid not in self._inflight
                            and self._item_by_cid_locked(cid) is None
                            and self._cid_meta.get(cid) is None)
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
            item = self._item_by_cid_locked(cid)
            if item is not None:
                self._remove_locked(item)
                if self.priority_v2:
                    self._unregister_item_locked(item)
            if already_done and item is None:
                # Callback de finalización duplicado: no cuenta dos veces.
                self.duplicate_completions += 1
                return
            ev = (str(getattr(candidate, "event_id", "") or "")
                  if not isinstance(candidate, str) else "")
            meta = None
            if self.priority_v2:
                meta = self._cid_meta.pop(cid, None)
                if meta is not None:
                    ev = str(meta.get("event") or ev)
                    self._dec_active_locked(ev)
            real = self._record_attempt_locked(ev, res, post_failure)
            if meta is not None:
                if meta.get("is_first"):
                    if real:
                        self.first_candidate_processed += 1
                    else:
                        self.first_candidate_not_processed += 1
                    self._first_ids.pop(cid, None)
                if real and ev:
                    self._event_processed.add(ev)
                if ev:
                    self._maybe_finalize_event_locked(ev)
            self.completed += 1

    def requeue(self, candidate: FrameCandidate, *, priority: int | None = None) -> None:
        """Devuelve un candidato fallido a la cola (sin romper la deduplicación)."""
        cid = candidate.candidate_id
        prio = candidate.priority if priority is None else int(priority)
        with self._lock:
            self._inflight.discard(cid)
            self._inflight_cameras.discard(str(candidate.camera_id))
            self._seq += 1
            if self.priority_v2:
                meta = self._cid_meta.get(cid) or {}
                is_first = bool(meta.get("is_first"))
                pv2 = 0 if is_first else (prio if priority is not None
                                          else self._priority_v2(candidate))
                track = self._track_key_v2(candidate)
                item = _Queued(pv2, self._seq, candidate, self.clock(),
                               is_first, pv2, track)
                heapq.heappush(self._heap, item)
                if not is_first:
                    self._improvement_by_track[track] = item
                if cid not in self._cid_meta:
                    ev = str(candidate.event_id or "")
                    self._cid_meta[cid] = {
                        "event": ev, "camera": str(candidate.camera_id),
                        "is_first": is_first, "track": track}
                    self._event_active[ev] = self._event_active.get(ev, 0) + 1
            else:
                heapq.heappush(self._heap, _Queued(prio, self._seq, candidate, self.clock()))

    # -- estado ---------------------------------------------------------

    def prune(self, now: float | None = None) -> list[tuple[str, str]]:
        """Retira caducados (según prioridad si V2) y devuelve (cid, motivo)."""
        now = float(self.clock() if now is None else now)
        with self._lock:
            evictions = self._prune_locked(now)
        self._flush_deferrals()
        self._notify(evictions)
        return [(c.candidate_id, r) for c, r in evictions]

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
            "priority_v2": bool(self.priority_v2),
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
            # V3/F3: contadores de prioridades y cola diferida.
            "first_candidate_created": int(self.first_candidate_created),
            "first_candidate_processed": int(self.first_candidate_processed),
            "first_candidate_not_processed": int(
                self.first_candidate_not_processed),
            "first_candidate_expired": int(self.first_candidate_expired),
            "first_candidate_deferred": int(self.first_candidate_deferred),
            "first_candidate_replaced": int(self.first_candidate_replaced),
            "improvement_replaced": int(self.improvement_replaced),
            "improvement_dropped": int(self.improvement_dropped),
            "camera_starvation": int(self.camera_starvation),
            "event_without_inference": int(self.event_without_inference),
            "events_created": len(self._event_created),
            "events_processed": len(self._event_processed),
            "events_with_inference": len(self._event_processed),
            "events_lost": len(self._event_lost),
            "events_pending_recovery": len(
                self._event_deferred - self._event_processed - self._event_lost),
            "events_unresolved": len(
                self._event_created - self._event_processed
                - self._event_lost - self._event_deferred),
            "event_terminal_outcomes": dict(self.event_terminal_outcomes),
            "event_lost_by_attempt": dict(self.event_lost_by_attempt),
            # V4/S02: resultado explícito de intento (inferencia real separada).
            "attempts": dict(self.attempts),
            "attempts_unknown": int(self.attempts_unknown),
            "attempts_post_failure": int(self.post_failures),
            "inferences_real": int(self.inferences_real),
            "duplicate_completions": int(self.duplicate_completions),
            "deferred_pending": len(self._deferred),
            "deferred_inflight": len(self._deferred_inflight),
            "deferred_bytes_queued": int(self.deferred_bytes_queued),
            "deferred_rejected": int(self.deferred_rejected),
            "deferred_budget_denied": int(self.deferred_budget_denied),
            "deferred_consumed": int(self.deferred_consumed),
            "deferred_completed_real": int(self.deferred_completed_real),
            "deferred_completed_failed": int(self.deferred_completed_failed),
            "deferred_expired": int(self.deferred_expired),
            "deferred_discarded_resolved": int(
                self.deferred_discarded_resolved),
            "deferred_interrupted": int(self.deferred_interrupted),
            "deferred_duplicate_completions": int(
                self.deferred_duplicate_completions),
            "eviction_reasons": dict(self.eviction_reasons),
            "drop_reasons": dict(self.drop_reasons),
            "camera_served": dict(self._served_camera),
        }

    # -- cola diferida ---------------------------------------------------
    def _event_resolved_locked(self, event_id: str) -> bool:
        return bool(event_id) and event_id in self._event_processed

    def _finalize_deferred_event_locked(self, event_id: str) -> None:
        """Cierra el estado diferido del evento si ya no le quedan referencias."""
        if not event_id:
            return
        if any(str(e.get("event_id") or "") == event_id
               for e in self._deferred):
            return
        if event_id in self._deferred_inflight.values():
            return
        self._event_deferred.discard(event_id)
        if event_id in self._event_processed:
            self._maybe_finalize_event_locked(event_id)
        else:
            self._update_lost_locked(event_id)
            self._maybe_finalize_event_locked(event_id)

    def _pop_deferred_locked(self, now: float) -> tuple[dict | None, object, str]:
        """Saca la siguiente entrada válida bajo lock.

        Devuelve ``(entry, reserva_a_liberar, estado)`` con estado en
        ``ok|empty|ttl|resolved``. La reserva se libera fuera del lock.
        """
        while self._deferred:
            entry = self._deferred.popleft()
            cid = str(entry.get("candidate_id") or "")
            ev = str(entry.get("event_id") or "")
            self._deferred_ids.discard(cid)
            self.deferred_bytes_queued = max(
                0, self.deferred_bytes_queued
                - int(entry.get("bytes") or 0))
            reserva = self._deferred_reserved.pop(cid, None)
            edad = now - float(entry.get("queued_at") or now)
            if (self.deferred_max_age_s > 0
                    and edad > self.deferred_max_age_s):
                self.deferred_expired += 1
                self.drop_reasons["deferred_ttl"] += 1
                self._finalize_deferred_event_locked(ev)
                return None, reserva, "ttl"
            if self._event_resolved_locked(ev):
                self.deferred_discarded_resolved += 1
                self.drop_reasons["deferred_resolved"] += 1
                self._finalize_deferred_event_locked(ev)
                return None, reserva, "resolved"
            return entry, reserva, "ok"
        return None, None, "empty"

    def pop_deferred(self, *, ahora: float | None = None) -> dict | None:
        """Compatibilidad V3: saca una referencia y libera su presupuesto.

        Mantiene la semántica histórica (no marca inflight). El consumidor
        productivo usa :meth:`take_deferred` / :meth:`complete_deferred`.
        """
        now = float(self.clock() if ahora is None else ahora)
        while True:
            with self._lock:
                entry, reserva, estado = self._pop_deferred_locked(now)
            self._release_reservation(reserva)
            if estado == "empty":
                return None
            if estado == "ok":
                return dict(entry)
            # ttl/resolved: seguir con la siguiente entrada

    def take_deferred(self, *, ahora: float | None = None) -> dict | None:
        """Reclama una entrada diferida para el consumidor productivo.

        - respeta TTL de cola (caducadas se descartan y liberan presupuesto);
        - descarta si el evento ya quedó resuelto antes de empezar;
        - marca la referencia como ``inflight`` para impedir doble consumo y
          permitir una liberación/cierre único con :meth:`complete_deferred`.
        """
        now = float(self.clock() if ahora is None else ahora)
        while True:
            entry = None
            with self._lock:
                if self._closed:
                    return None
                cand_entry, reserva, estado = self._pop_deferred_locked(now)
                if estado == "ok":
                    cid = str(cand_entry.get("candidate_id") or "")
                    ev = str(cand_entry.get("event_id") or "")
                    if cid in self._deferred_inflight:
                        # Nunca dos consumidores con la misma referencia.
                        self.deferred_duplicate_completions += 1
                        self._finalize_deferred_event_locked(ev)
                        estado = "resolved"
                    else:
                        self._deferred_inflight[cid] = ev
                        self.deferred_consumed += 1
                        entry = dict(cand_entry)
            self._release_reservation(reserva)
            if estado == "empty":
                return None
            if estado in ("ttl", "resolved"):
                continue
            return entry

    def sweep_deferred(self, *, ahora: float | None = None) -> int:
        """Barrido TTL de la cola diferida sin depender de nuevos candidatos."""
        now = float(self.clock() if ahora is None else ahora)
        if self.deferred_max_age_s <= 0:
            return 0
        dropped = 0
        reservas = []
        eventos = set()
        with self._lock:
            keep = collections.deque()
            for entry in self._deferred:
                edad = now - float(entry.get("queued_at") or now)
                if edad > self.deferred_max_age_s:
                    cid = str(entry.get("candidate_id") or "")
                    ev = str(entry.get("event_id") or "")
                    self._deferred_ids.discard(cid)
                    self.deferred_bytes_queued = max(
                        0, self.deferred_bytes_queued
                        - int(entry.get("bytes") or 0))
                    reservas.append(self._deferred_reserved.pop(cid, None))
                    self.deferred_expired += 1
                    self.drop_reasons["deferred_ttl"] += 1
                    dropped += 1
                    if ev:
                        eventos.add(ev)
                else:
                    keep.append(entry)
            self._deferred = keep
            for ev in eventos:
                self._finalize_deferred_event_locked(ev)
        for r in reservas:
            self._release_reservation(r)
        return dropped

    def complete_deferred(self, candidate_id: str, result=None, *,
                          post_failure: bool = False) -> bool:
        """Resultado terminal de una referencia diferida; idempotente."""
        cid = str(candidate_id or "")
        res = normalize_attempt_result(result)
        with self._lock:
            if cid in self._deferred_completed_set:
                self.deferred_duplicate_completions += 1
                return False
            if cid not in self._deferred_inflight:
                self.deferred_duplicate_completions += 1
                return False
            ev = self._deferred_inflight.pop(cid)
            self._remember_deferred_completed_locked(cid)
            real = self._record_attempt_locked(ev, res, post_failure)
            if real:
                self.deferred_completed_real += 1
                if ev:
                    self._event_processed.add(ev)
            else:
                self.deferred_completed_failed += 1
            self._finalize_deferred_event_locked(ev)
        return True

    def _remember_deferred_completed_locked(self, cid: str) -> None:
        self._deferred_completed_set.add(cid)
        self._deferred_completed_ids.append(cid)
        while len(self._deferred_completed_ids) > self.max_seen:
            old = self._deferred_completed_ids.popleft()
            self._deferred_completed_set.discard(old)

    def drop_all_deferred(self, *, cause: str = "cierre",
                          journal_path: str | None = None,
                          generation: str = "") -> dict:
        """Descarta lo pendiente al cerrar/cambiar generación y deja diario.

        Los bytes son volátiles: NO se promete recuperación, solo se registra
        un diario mínimo de estados (sin imágenes ni datos sensibles).
        """
        now = self.clock()
        entries: list[dict] = []
        reservas = []
        with self._lock:
            entries = list(self._deferred)
            self._deferred.clear()
            self._deferred_ids.clear()
            reservas = list(self._deferred_reserved.values())
            self._deferred_reserved.clear()
            # Inflight abandonado también se registra como interrumpido.
            for cid, ev in list(self._deferred_inflight.items()):
                entries.append({"candidate_id": cid, "event_id": ev,
                                "bytes": 0, "reason": "inflight"})
            self._deferred_inflight.clear()
            self.deferred_bytes_queued = 0
            for e in entries:
                self.deferred_interrupted += 1
                self._finalize_deferred_event_locked(str(e.get("event_id") or ""))
        for r in reservas:
            self._release_reservation(r)
        total = sum(int(e.get("bytes") or 0) for e in entries)
        journal_rows = [{
            "ts": now, "generation": str(generation or ""),
            "cause": cause, "state": "interrupted",
            "candidate_id": str(e.get("candidate_id") or ""),
            "event_id": str(e.get("event_id") or ""),
            "camera_id": str(e.get("camera_id") or ""),
            "frame_ts": float(e.get("frame_ts") or 0.0),
            "queued_at": float(e.get("queued_at") or 0.0),
            "reason": str(e.get("reason") or ""),
            "bytes": int(e.get("bytes") or 0),
        } for e in entries]
        written = 0
        if journal_path and journal_rows:
            try:
                import json
                os.makedirs(os.path.dirname(journal_path) or ".", exist_ok=True)
                with open(journal_path, "a", encoding="utf-8") as fh:
                    for row in journal_rows:
                        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                        written += 1
            except OSError:
                written = 0
        return {"dropped": len(entries), "bytes": total,
                "journal_rows": written, "journal_path": journal_path or ""}

    def deferred_snapshot(self) -> list[dict]:
        with self._lock:
            return [{k: v for k, v in e.items()
                     if k not in ("candidate", "payload")}
                    for e in self._deferred]

    def close(self) -> None:
        """Impide nuevas transferencias (las ya encoladas pueden drenarse)."""
        with self._lock:
            self._closed = True

    def clear(self) -> None:
        reservas = []
        with self._lock:
            self._heap.clear()
            self._inflight.clear()
            self._inflight_cameras.clear()
            self._improvement_by_track.clear()
            self._cid_meta.clear()
            self._skips_camera.clear()
            self._pending_defer.clear()
            reservas = list(self._deferred_reserved.values())
            self._deferred_reserved.clear()
            self._deferred.clear()
            self._deferred_ids.clear()
            self._deferred_inflight.clear()
            self.deferred_bytes_queued = 0
        for r in reservas:
            self._release_reservation(r)
