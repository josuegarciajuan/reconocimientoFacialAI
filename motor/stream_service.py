"""Supervisor del pipeline de stream: une workers, broker y spool.

Mantiene la regla clave del diseño: un candidato **nunca** se pierde en
silencio. Si el broker acepta, el frame queda reservado hasta que se consume; si
el broker lo descarta por frescura o capacidad, se libera el fotograma y se
cuenta la causa; si está duplicado, se libera.

La evidencia ya aceptada (cruces, clips, paquetes persistidos) nunca se toca:
el backpressure solo afecta a trabajo de inferencia que aún no ha empezado.

Módulo testeable con workers y spool inyectados (sin RTSP ni modelos).
"""
from __future__ import annotations

import dataclasses
import time
import uuid
from typing import Callable

from motor.core.evidence_spool import EvidenceSpool
from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import EvidencePacket, FrameCandidate, InstanceRef
from motor.evidence_clip_writer import ClipJob


class StreamSupervisor:
    def __init__(
        self,
        *,
        spool: EvidenceSpool,
        broker: CandidateBroker,
        generation: str,
        instance: str = "rf",
        config_hash: str = "",
        clock: Callable[[], float] = time.time,
        clip_writer=None,
        clip_fps: int = 12,
        persist_on_close: bool = False,
        release: Callable[[FrameCandidate], None] | None = None,
        max_persisted: int = 20000,
    ):
        self.spool = spool
        self.broker = broker
        self.generation = str(generation)
        self.instance = str(instance)
        self.config_hash = str(config_hash)
        self.clock = clock
        self.clip_writer = clip_writer
        self.clip_fps = max(1, int(clip_fps))
        # El paquete de evidencia en disco es la red de seguridad ante
        # saturación, no un archivo por evento: por defecto NO se persiste al
        # cerrar (la publicación ya es idempotente y el clip cubre la evidencia).
        self.persist_on_close = bool(persist_on_close)
        self._queued: set[str] = set()
        # V4/S05: deduplicación de persistidos acotada (antes crecía sin tope).
        import collections
        self._persisted: set[str] = set()
        self._persisted_order: "collections.deque[str]" = collections.deque()
        self.max_persisted = max(100, int(max_persisted or 20000))
        self.persisted_evicted = 0
        # V4.1/R01.5: escrituras rechazadas por cuota/reserva (visibilidad).
        self.spool_rejected = 0
        # V4.2/Q01.7: motivo agregado de cada rechazo del spool.
        self.spool_rejected_reasons: dict[str, int] = {}
        self.events_closed = 0
        self.clips_submitted = 0
        self.clips_dropped = 0
        # Liberación del fotograma sin depender del worker (el broker puede
        # descartar un candidato por frescura fuera del hilo de la cámara).
        self._release = release
        self.evicted_stale = 0
        self.evicted_replaced = 0

    # -- candidatos -----------------------------------------------------

    def submit(self, worker, candidate: FrameCandidate) -> SubmitResult:
        res = self.broker.submit(candidate)
        if res is SubmitResult.ACCEPTED:
            self._queued.add(candidate.candidate_id)
        elif res is SubmitResult.DUPLICATE:
            worker.release_candidate(candidate)
        elif res is SubmitResult.FULL:
            self._persist(worker, [candidate], candidate.event_id, ())
            worker.release_candidate(candidate)
        elif res in (SubmitResult.STALE, SubmitResult.DROPPED):
            # El broker ya lo retiró: no se persiste (sería trabajo obsoleto) y
            # el fotograma se libera inmediatamente.
            worker.release_candidate(candidate)
        return res

    def drop_candidate(self, worker, candidate: FrameCandidate) -> None:
        """Descarta un candidato por backpressure (sin spool ni inferencia)."""
        self._queued.discard(candidate.candidate_id)
        worker.release_candidate(candidate)

    def drop_evicted(self, candidate: FrameCandidate, reason: str = "") -> None:
        """El broker retiró un candidato pendiente (frescura o capacidad).

        Se libra el fotograma fijado del búfer para que la memoria quede acotada
        y se cuenta la causa. La evidencia ya aceptada (clips, cruces, paquetes
        persistidos) no se toca.
        """
        self._queued.discard(candidate.candidate_id)
        if reason == "stale":
            self.evicted_stale += 1
        else:
            self.evicted_replaced += 1
        if self._release is not None:
            try:
                self._release(candidate)
            except Exception:  # noqa: BLE001 — una métrica nunca rompe el flujo
                pass

    def complete_candidate(self, worker, candidate: FrameCandidate,
                           result=None, *, post_failure: bool = False) -> None:
        """El consumidor terminó con el candidato: liberar el frame."""
        self.broker.complete(candidate, result=result,
                             post_failure=post_failure)
        self._queued.discard(candidate.candidate_id)
        worker.release_candidate(candidate)

    def complete_with(self, release, candidate: FrameCandidate,
                      result=None, *, post_failure: bool = False) -> None:
        """Igual que `complete_candidate`, pero con una función de liberación."""
        self.broker.complete(candidate, result=result,
                             post_failure=post_failure)
        self._queued.discard(candidate.candidate_id)
        release(candidate)

    # -- cierre de evento ----------------------------------------------

    def on_event_closed(self, worker, event: dict) -> None:
        candidates: list[FrameCandidate] = list(event.get("candidates") or [])
        keep = bool(event.get("keep_evidence"))
        if keep and candidates:
            if self.persist_on_close:
                self._persist(worker, candidates, event.get("event_id") or "",
                              event.get("reasons") or ())
            self._submit_clip(worker, event, candidates)
        for c in candidates:
            if c.candidate_id in self._queued:
                continue  # el broker todavía necesita el fotograma
            worker.release_candidate(c)
        # V4/S05: cierre explícito del evento en el broker. Solo compacta si
        # ya no quedan activos, pendientes, en vuelo ni diferidos; si quedan,
        # el broker los cerrará en cuanto drenen.
        self.events_closed += 1
        close_event = getattr(self.broker, "close_event", None)
        if callable(close_event):
            try:
                close_event(str(event.get("event_id") or ""))
            except Exception:  # noqa: BLE001 — el cierre nunca rompe el flujo
                pass

    def _remember_persisted(self, cid: str) -> None:
        if cid in self._persisted:
            return
        self._persisted.add(cid)
        self._persisted_order.append(cid)
        while len(self._persisted_order) > self.max_persisted:
            old = self._persisted_order.popleft()
            self._persisted.discard(old)
            self.persisted_evicted += 1

    def _submit_clip(self, worker, event: dict, candidates: list[FrameCandidate]) -> None:
        """Encola un clip corto del evento útil (nunca bloquea el reconocimiento)."""
        if self.clip_writer is None or not candidates:
            return
        buffer = getattr(worker, "buffer", None)
        frames = []
        if buffer is not None:
            tss = [c.frame_ts for c in candidates]
            for f in buffer.frames_between(min(tss), max(tss)):
                frames.append((f.frame_idx, f.frame_ts, f.jpeg))
        event_id = str(event.get("event_id") or f"evt-{uuid.uuid4().hex[:8]}")
        # Ritmo real del clip: los fotogramas del búfer NO llegan a `clip_fps`
        # (el JPEG se muestrea a `buffer_fps`). Usar el fps nominal hacía que el
        # clip se reprodujera acelerado y descuadrara con su `frame_ts`.
        fps = self.clip_fps
        tss = sorted(float(f[1]) for f in frames)
        if len(tss) >= 2 and (tss[-1] - tss[0]) > 0:
            fps = max(1, min(30, int(round((len(tss) - 1) / (tss[-1] - tss[0])))))
        job = ClipJob(
            clip_id=event_id,
            local_id=candidates[0].local_id,
            camera_id=candidates[0].camera_id,
            event_id=event_id,
            frames=frames,
            fps=fps,
            meta={"reasons": list(event.get("reasons") or ())},
        )
        if self.clip_writer.submit(job):
            self.clips_submitted += 1
        else:
            self.clips_dropped += 1

    # -- persistencia ---------------------------------------------------

    def _persist(self, worker, candidates: list[FrameCandidate], event_id: str,
                 reasons) -> EvidencePacket | None:
        fresh = [c for c in candidates if c.candidate_id not in self._persisted]
        if not fresh:
            return None

        buffer = getattr(worker, "buffer", None)
        jpegs: dict[str, bytes] = {}
        if buffer is not None:
            for c in fresh:
                frame = buffer.get(c.frame_idx)
                if frame is not None:
                    jpegs[c.candidate_id] = frame.jpeg

        ts = [c.frame_ts for c in fresh]
        packet = EvidencePacket(
            packet_id=f"{event_id}-{uuid.uuid4().hex[:8]}",
            event_id=event_id,
            instance=InstanceRef(instance=self.instance, run_generation=self.generation),
            local_id=fresh[0].local_id,
            camera_id=fresh[0].camera_id,
            generation=self.generation,
            started_at=min(ts),
            ended_at=max(ts),
            candidates=fresh,
            files={},
            config_hash=self.config_hash,
            reasons=tuple(reasons),
            created_at=self.clock(),
        )
        res = self.spool.write_packet(packet, jpegs)
        if res is None and hasattr(self.spool, "rejected"):
            # V4.2/Q01.7 (H5): write_packet devolvió None (cuota llena / reserva
            # de disco / lock ocupado / índice pendiente). NO se ha persistido:
            # no marcar los candidatos como persistidos, no devolver paquete y
            # contar el rechazo con su motivo. Antes se confirmaba falsamente.
            self.spool_rejected += 1
            reason = str(getattr(self.spool, "last_reject_reason", "") or "desconocido")
            self.spool_rejected_reasons[reason] = (
                self.spool_rejected_reasons.get(reason, 0) + 1)
            return None
        for c in fresh:
            self._remember_persisted(c.candidate_id)
        return packet

    # -- métricas -------------------------------------------------------

    def stats(self) -> dict:
        return {
            "generation": self.generation,
            "instance": self.instance,
            "broker": self.broker.stats(),
            "spool": dataclasses.asdict(self.spool.stats()),
            "queued": len(self._queued),
            "persisted": len(self._persisted),
            "persisted_max": self.max_persisted,
            "persisted_evicted": self.persisted_evicted,
            "spool_rejected": self.spool_rejected,
            "spool_rejected_reasons": dict(self.spool_rejected_reasons),
            "events_closed": self.events_closed,
            "evicted_stale": self.evicted_stale,
            "evicted_replaced": self.evicted_replaced,
            "clips": {
                "submitted": self.clips_submitted,
                "dropped": self.clips_dropped,
                "writer": self.clip_writer.stats() if self.clip_writer else None,
            },
        }
