"""Sincronizacion estricta imagen-percepcion.

Cada resultado se asocia a la identidad completa de un fotograma
(ambito, camara, sesion, generacion, secuencia). La asociacion NO depende del
orden de llegada: se valida identidad, generacion, tiempo, calidad, cobertura y
capacidades obligatorias.

Reglas duras:

* Si un resultado no existe, caduca o no supera la validacion, la percepcion se
  declara incompleta/degradada/caducada con su causa. JAMAS se reutiliza el
  esqueleto anterior como si fuera actual.
* Un resultado de otra generacion o de otro fotograma se rechaza y se cuenta.
* Un resultado que llega fuera de orden no hace retroceder el estado publicado.
* La memoria del registro pendiente esta acotada.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .inference import InferenceOutcome, PoseOutput
from .timing import FrameIdentity, US_PER_MS

VALID_REASONS = (
    "ok", "no_result", "pending", "expired", "deadline_exceeded",
    "degraded", "low_quality", "degraded_quality", "capability_missing",
    "out_of_order", "stale_generation", "unknown_frame", "mismatch",
)


@dataclass(frozen=True)
class PublishedPerception:
    """Vista publicada: fotograma REALMENTE analizado + su resultado correspondiente."""

    valid: bool
    reason: str
    frame: Optional[FrameIdentity]
    outcome: Optional[InferenceOutcome]
    age_us: Optional[int]
    age_kind: str                      # origin | recv | unknown
    quality: Optional[float]
    checks: dict = field(default_factory=dict)
    seq: Optional[int] = None
    generation: Optional[int] = None
    frame_id: Optional[str] = None

    def as_dict(self) -> dict:
        out = {
            "valid": self.valid, "reason": self.reason,
            "frame": self.frame.as_dict() if self.frame else None,
            "frame_id": self.frame_id, "seq": self.seq, "generation": self.generation,
            "age_us": self.age_us, "age_kind": self.age_kind,
            "quality": self.quality, "checks": dict(self.checks),
        }
        if self.outcome is not None:
            out["pose"] = {
                "status": self.outcome.pose.status, "reason": self.outcome.pose.reason,
                "quality": self.outcome.pose.quality, "detected": self.outcome.pose.detected,
                "provider": self.outcome.pose.provider, "is_real": self.outcome.pose.is_real,
                "joints": self.outcome.pose.joints,
            }
            out["inference_us"] = self.outcome.inference_us
            out["provider_key"] = self.outcome.provider_key
        else:
            out["pose"] = None
        return out


@dataclass(frozen=True)
class SubmitResult:
    accepted: bool
    reason: str
    published: bool
    perception: Optional[PublishedPerception] = None

    def as_dict(self) -> dict:
        return {"accepted": self.accepted, "reason": self.reason, "published": self.published}


class FrameResultAssociator:
    def __init__(self, *, max_age_us: int = 300_000, min_quality: float = 0.5,
                 required_capabilities: Iterable[str] = ("body.pose2d",),
                 max_pending: int = 64, max_wait_us: int = 2_000_000):
        self.max_age_us = int(max_age_us)
        self.min_quality = float(min_quality)
        self.required_capabilities = tuple(required_capabilities)
        self.max_pending = int(max_pending)
        self.max_wait_us = int(max_wait_us)
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[FrameIdentity, int, Optional[int]]] = {}
        self._pending_order: list[str] = []
        self._generation: dict[tuple, int] = {}
        self._last_published_seq: dict[tuple, int] = {}
        self._current: dict[tuple, PublishedPerception] = {}
        self._last_valid: dict[tuple, PublishedPerception] = {}
        self._counters = {
            "expected": 0, "submitted": 0, "published": 0, "rejected": 0,
            "expired": 0, "mismatches": 0, "stale_generation": 0,
            "out_of_order": 0, "unknown_frame": 0, "abandoned": 0,
            "result_missing": 0, "degraded": 0, "low_quality": 0,
            "capability_missing": 0, "evicted_pending": 0,
        }

    # -- registro ------------------------------------------------------------
    def expect(self, frame: FrameIdentity, *, expected_at_us: Optional[int] = None,
               deadline_us: Optional[int] = None) -> None:
        """Una inferencia va a ejecutarse para este fotograma."""
        with self._lock:
            key = frame.source_key
            prev_gen = self._generation.get(key)
            if prev_gen is None or frame.generation > prev_gen:
                # nueva generacion: se purga lo pendiente de generaciones anteriores
                stale = [fid for fid, (ident, _e, _d) in self._pending.items()
                         if ident.source_key == key and ident.generation < frame.generation]
                for fid in stale:
                    self._pending.pop(fid, None)
                    self._counters["abandoned"] += 1
                    if fid in self._pending_order:
                        self._pending_order.remove(fid)
                self._generation[key] = frame.generation
                self._current.pop(key, None)
                self._last_published_seq.pop(key, None)
                self._last_valid.pop(key, None)
            if frame.frame_id in self._pending:
                return  # ya registrado (dedup)
            if len(self._pending) >= self.max_pending:
                oldest = self._pending_order.pop(0) if self._pending_order else None
                if oldest is not None:
                    self._pending.pop(oldest, None)
                    self._counters["evicted_pending"] += 1
                    self._counters["result_missing"] += 1
            self._pending[frame.frame_id] = (
                frame, int(expected_at_us if expected_at_us is not None else frame.t_recv_us),
                int(deadline_us) if deadline_us is not None else None)
            self._pending_order.append(frame.frame_id)
            self._counters["expected"] += 1

    # -- llegada de un resultado --------------------------------------------
    def submit(self, outcome: InferenceOutcome, *, now_us: int) -> SubmitResult:
        with self._lock:
            self._counters["submitted"] += 1
            entry = self._pending.get(outcome.frame_id)
            key = (outcome.scope, outcome.camera_id, outcome.session_id)
            if entry is None:
                current_gen = self._generation.get(key)
                if current_gen is not None and outcome.generation < current_gen:
                    self._counters["stale_generation"] += 1
                    self._counters["rejected"] += 1
                    return SubmitResult(False, "stale_generation", False)
                self._counters["rejected"] += 1
                self._counters["unknown_frame"] += 1
                return SubmitResult(False, "unknown_frame", False)
            identity, _exp_at, deadline = entry

            # 1. identidad completa (un resultado que no corresponde NO consume la espera)
            if not identity.matches(frame_id=outcome.frame_id, generation=outcome.generation,
                                    seq=outcome.seq, scope=outcome.scope,
                                    camera_id=outcome.camera_id, session_id=outcome.session_id):
                self._counters["mismatches"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "mismatch", False)

            self._pending.pop(outcome.frame_id, None)
            if outcome.frame_id in self._pending_order:
                self._pending_order.remove(outcome.frame_id)

            # 2. generacion vigente
            key = identity.source_key
            current_gen = self._generation.get(key, identity.generation)
            if outcome.generation != current_gen or identity.generation != current_gen:
                self._counters["stale_generation"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "stale_generation", False)

            # 3. edad: origen real si es comparable; si no, edad de recepcion (parcial)
            age, age_kind = self._age(outcome, now_us)
            if age is not None and age > self.max_age_us:
                self._counters["expired"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "expired", False)
            if deadline is not None and int(now_us) > deadline:
                self._counters["expired"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "deadline_exceeded", False)

            # 4. calidad / estado de la pose
            pose = outcome.pose
            checks = {"identity": True, "generation": True, "temporal": True,
                      "age_kind": age_kind}
            if pose.status == "degraded":
                self._counters["degraded"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "degraded", False)
            if pose.status == "ok" and float(pose.quality) < self.min_quality:
                self._counters["low_quality"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "low_quality", False)

            # 5. capacidades obligatorias
            available_caps = {"body.pose2d"} if pose is not None else set()
            missing = [c for c in self.required_capabilities if c not in available_caps]
            if missing:
                self._counters["capability_missing"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "capability_missing", False)

            # 6. orden: un resultado viejo no hace retroceder el estado publicado
            gen_key = identity.generation_key
            last_seq = self._last_published_seq.get(gen_key)
            if last_seq is not None and identity.seq <= last_seq:
                self._counters["out_of_order"] += 1
                self._counters["rejected"] += 1
                return SubmitResult(False, "out_of_order", False)
            self._last_published_seq[gen_key] = identity.seq

            perception = PublishedPerception(
                valid=True, reason="ok", frame=identity, outcome=outcome, age_us=age,
                age_kind=age_kind, quality=float(pose.quality), checks=checks,
                seq=identity.seq, generation=identity.generation, frame_id=identity.frame_id)
            self._current[key] = perception
            self._last_valid[key] = perception
            self._counters["published"] += 1
            return SubmitResult(True, "ok", True, perception)

    @staticmethod
    def _age(outcome: InferenceOutcome, now_us: int) -> tuple[Optional[int], str]:
        if outcome.t_origin_us is not None and outcome.origin_clock == outcome.recv_clock:
            return int(outcome.inference_completed_us) - int(outcome.t_origin_us), "origin"
        if outcome.recv_clock:
            return int(outcome.inference_completed_us) - int(outcome.t_recv_us), "recv"
        return None, "unknown"

    # -- consulta del estado vigente ----------------------------------------
    def current(self, source_key: tuple, *, now_us: int) -> PublishedPerception:
        """Estado actual. Si el ultimo resultado caduco, lo dice: no reutiliza otro."""
        with self._lock:
            cur = self._current.get(source_key)
            if cur is None:
                return PublishedPerception(False, "no_result", None, None, None, "unknown", None)
            age = cur.age_us
            if now_us is not None and age is not None:
                age = int(age) + max(0, int(now_us) - int(cur.outcome.inference_completed_us))
            if age is not None and age > self.max_age_us:
                return PublishedPerception(False, "expired", cur.frame, cur.outcome, age,
                                           cur.age_kind, cur.quality, cur.checks, cur.seq,
                                           cur.generation, cur.frame_id)
            return PublishedPerception(cur.valid, cur.reason, cur.frame, cur.outcome, age,
                                       cur.age_kind, cur.quality, cur.checks, cur.seq,
                                       cur.generation, cur.frame_id)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def expire_missing(self, now_us: int) -> int:
        """Fotogramas pendientes cuyo resultado nunca llego dentro del plazo."""
        with self._lock:
            expired = []
            for fid, (ident, exp_at, _dl) in self._pending.items():
                if int(now_us) - exp_at > self.max_wait_us:
                    expired.append(fid)
            for fid in expired:
                self._pending.pop(fid, None)
                if fid in self._pending_order:
                    self._pending_order.remove(fid)
                self._counters["result_missing"] += 1
            return len(expired)

    def cancel(self, frame_id: str, *, reason: str = "inference_failed") -> bool:
        """Se abandona una expectativa porque la inferencia fallo (no es un resultado)."""
        with self._lock:
            if frame_id not in self._pending:
                return False
            self._pending.pop(frame_id, None)
            if frame_id in self._pending_order:
                self._pending_order.remove(frame_id)
            self._counters["cancelled"] = self._counters.get("cancelled", 0) + 1
            return True

    def on_generation_change(self, source_key: tuple) -> None:
        """La fuente reconecto: se descarta el estado de la generacion anterior."""
        with self._lock:
            self._current.pop(source_key, None)
            self._last_valid.pop(source_key, None)
            self._last_published_seq = {k: v for k, v in self._last_published_seq.items()
                                        if k[:3] != source_key}

    def counters(self) -> dict:
        with self._lock:
            return dict(self._counters)

    def stats(self) -> dict:
        with self._lock:
            current = {}
            for key, p in self._current.items():
                current[":".join(key)] = {
                    "frame_id": p.frame_id, "seq": p.seq, "generation": p.generation,
                    "valid": p.valid, "quality": p.quality, "provider": p.outcome.pose.provider,
                }
            return {"pending": len(self._pending), "current": current,
                    "counters": dict(self._counters)}
