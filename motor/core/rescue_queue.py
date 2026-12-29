"""Cola diferida idempotente para el rescate multiframe (V3/F11B).

Diseño (contrato F11A §6 / §11.4):
- **Sin hilos propios**: es una estructura de datos thread-safe (lock interno);
  el worker que la usa decide cuándo ejecuta los trabajos (1 trabajador).
- **Clock inyectado**: ``clock`` se pasa en el constructor (determinismo, I8).
- **Idempotencia por evidencia**: ``evidence_id = <generation>:<session_key>``;
  un segundo enqueue de la misma evidencia devuelve ``duplicate_session``
  aunque el trabajo ya haya terminado (registro terminal acotado).
- **Cola limitada**: ``max_queue`` (config ``RF_RESCUE_MAX_QUEUE``); al llenarse
  devuelve ``queue_full`` sin crecer.
- **Prioridad baja y due_ts**: los trabajos se ordenan por prioridad, fecha de
  vencimiento y secuencia; la cola respeta ``due_ts``.
- **Pausa automática por governor F2**: si el governor no permite la prioridad
  de restauración (7), la cola se pausa y los pendientes se reanudan al volver
  a NORMAL.
- **Reintentos limitados**: ``max_attempts`` (por defecto 2: intento inicial +
  1 reintento); ``retry`` devuelve False al agotarlos.
- **Vigencia (I7)**: ``max_age_s`` descarta peticiones ya caducadas al encolar
  y los trabajos pendientes que expiran se drenan como terminales
  ``deferred``/``expired``.
"""
from __future__ import annotations

import collections
import dataclasses
import os
import threading
import time
from typing import Any

from motor.core.rescue_policy import (
    MAX_FRAMES,
    RescueRequest,
    normalize_reason,
)


@dataclasses.dataclass
class RescueJob:
    """Trabajo de rescate encolado (misma evidencia que sin_rostro)."""

    generation: str
    session_key: str
    reason: str = ""
    event_id: str = ""
    camera_id: str = ""
    local_id: int = 1
    frame_idx: int = 0
    ts: float = 0.0
    obs: Any = None
    material: list = dataclasses.field(default_factory=list)
    meta: dict = dataclasses.field(default_factory=dict)
    due_ts: float = 0.0
    priority: int = 7
    attempts: int = 0
    max_attempts: int = 2
    enqueued_at: float = 0.0
    expires_at: float = 0.0
    status: str = "queued"
    seq: int = 0
    last_error: str = ""
    payload: dict = dataclasses.field(default_factory=dict)
    bytes_estimado: int = 0
    reserva_bytes: int = 0

    @property
    def evidence_id(self) -> str:
        return f"{self.generation}:{self.session_key}"

    def to_request(self) -> RescueRequest:
        return RescueRequest(
            generation=self.generation, session_key=self.session_key,
            event_id=self.event_id, camera_id=self.camera_id,
            local_id=self.local_id, frame_idx=self.frame_idx, ts=self.ts,
            reason=self.reason, obs=self.obs, material=list(self.material),
            meta=dict(self.meta))


@dataclasses.dataclass
class EnqueueResult:
    """Resultado de encolar: ``ok``/``cause``/``job``; truthy si ok."""

    ok: bool
    cause: str = ""
    job: RescueJob | None = None

    def __bool__(self) -> bool:
        return bool(self.ok)


def _request_fields(request: Any) -> dict:
    if isinstance(request, RescueJob):
        return {
            "generation": request.generation,
            "session_key": request.session_key,
            "reason": request.reason,
            "event_id": request.event_id,
            "camera_id": request.camera_id,
            "local_id": request.local_id,
            "frame_idx": request.frame_idx,
            "ts": request.ts,
            "obs": request.obs,
            "material": list(request.material),
            "meta": dict(request.meta),
        }
    if isinstance(request, dict):
        return {
            "generation": str(request.get("generation") or ""),
            "session_key": str(request.get("session_key") or ""),
            "reason": request.get("reason", ""),
            "event_id": str(request.get("event_id") or ""),
            "camera_id": str(request.get("camera_id") or ""),
            "local_id": int(request.get("local_id") or 1),
            "frame_idx": int(request.get("frame_idx") or 0),
            "ts": float(request.get("ts") or 0.0),
            "obs": request.get("obs"),
            "material": list(request.get("material") or []),
            "meta": dict(request.get("meta") or {}),
        }
    return {
        "generation": str(getattr(request, "generation", "") or ""),
        "session_key": str(getattr(request, "session_key", "") or ""),
        "reason": getattr(request, "reason", ""),
        "event_id": str(getattr(request, "event_id", "") or ""),
        "camera_id": str(getattr(request, "camera_id", "") or ""),
        "local_id": int(getattr(request, "local_id", 1) or 1),
        "frame_idx": int(getattr(request, "frame_idx", 0) or 0),
        "ts": float(getattr(request, "ts", 0.0) or 0.0),
        "obs": getattr(request, "obs", None),
        "material": list(getattr(request, "material", None) or []),
        "meta": dict(getattr(request, "meta", None) or {}),
    }


class RescueQueue:
    """Cola diferida de rescate, determinista y sin hilos propios."""

    def __init__(self, *, max_queue: int = 64, max_attempts: int = 2,
                 max_age_s: float = 30.0, clock=None, priority: int = 7,
                 max_terminal: int = 2048, storage=None,
                 presupuesto=None, owner_id: str | None = None,
                 pid: int | None = None) -> None:
        self.max_queue = max(1, int(max_queue or 1))
        self.max_attempts = max(1, int(max_attempts or 1))
        try:
            self.max_age_s = max(0.0, float(max_age_s or 0.0))
        except (TypeError, ValueError):
            self.max_age_s = 0.0
        self.priority = int(priority)
        self._clock = clock if callable(clock) else time.time
        self._max_terminal = max(16, int(max_terminal or 2048))
        # F14B: integración con protección de almacenamiento (disco/memoria,
        # cola diferida) y presupuesto global F2 (categoría deferred).
        self.storage = storage
        self.presupuesto = (presupuesto if presupuesto is not None
                            else getattr(storage, "presupuesto", None))
        self.owner_id = str(owner_id or
                            f"rescue:{os.getpid()}")
        self.pid = int(pid if pid is not None else os.getpid())
        self._lock = threading.RLock()
        self._pending: dict[str, RescueJob] = {}
        self._running: dict[str, RescueJob] = {}
        self._terminal: collections.OrderedDict[str, str] = \
            collections.OrderedDict()
        self._reserved: dict[str, int] = {}
        self._seq = 0
        self._manual_paused = False
        self._governor_paused = False
        self._expired_out: list[RescueJob] = []
        self._counters = {
            "enqueued": 0, "completed": 0, "expired": 0,
            "duplicates": 0, "dropped_full": 0, "rejected_ttl": 0,
            "retries": 0, "pause_transitions": 0,
            "rejected_storage": 0, "rejected_budget": 0,
            "cancelled": 0,
        }
        self._by_status: dict[str, int] = {
            "matched": 0, "rejected": 0, "deferred": 0,
        }
        self._rejected_causes: dict[str, int] = {}
        self._enqueue_rejected_causes: dict[str, int] = {}

    # -- utilidades ------------------------------------------------------

    def _now(self, now: float | None = None) -> float:
        if now is not None:
            return float(now)
        try:
            return float(self._clock())
        except Exception:  # noqa: BLE001
            return time.time()

    @staticmethod
    def evidence_id(generation: str, session_key: str) -> str:
        return f"{generation}:{session_key}"

    @property
    def paused(self) -> bool:
        return bool(self._manual_paused or self._governor_paused)

    @property
    def pause_reason(self) -> str:
        if self._manual_paused:
            return "manual"
        if self._governor_paused:
            return "governor"
        return ""

    def is_known(self, evidence_id: str) -> bool:
        with self._lock:
            return (evidence_id in self._pending or evidence_id in self._running
                    or evidence_id in self._terminal)

    has = is_known

    def is_duplicate(self, evidence_id: str) -> bool:
        return self.is_known(evidence_id)

    # -- pausa / governor ------------------------------------------------

    def pause(self, reason: str = "manual") -> None:
        with self._lock:
            was = self.paused
            self._manual_paused = True
            if str(reason) == "governor":
                self._governor_paused = True
            if not was and self.paused:
                self._counters["pause_transitions"] += 1

    def resume(self) -> None:
        with self._lock:
            self._manual_paused = False
            self._governor_paused = False

    def update_governor(self, governor: Any, *, now: float | None = None
                        ) -> bool:
        """Ajusta la pausa automática según F2 (prioridad restauración=7)."""
        allow = True
        if governor is not None:
            fn = getattr(governor, "permite_prioridad", None)
            if callable(fn):
                try:
                    allow = bool(fn(7))
                except Exception:  # noqa: BLE001
                    allow = True
            else:
                estado = getattr(governor, "estado", None)
                if estado is not None:
                    try:
                        from motor.core.resource_governor import (
                            permite_prioridad as _perm)
                        allow = bool(_perm(str(estado), 7))
                    except Exception:  # noqa: BLE001
                        allow = str(estado).upper() == "NORMAL"
        with self._lock:
            new_paused = not allow
            if new_paused != self._governor_paused:
                self._counters["pause_transitions"] += 1
            self._governor_paused = new_paused
            return self.paused

    # -- presupuesto / almacenamiento (F14B) -----------------------------
    @staticmethod
    def _bytes_solicitud(fields: dict) -> int:
        """Estimación acotada de bytes del trabajo (material + meta)."""
        total = 0
        for item in fields.get("material") or []:
            crop = None
            if isinstance(item, (tuple, list)) and item:
                crop = item[0]
            else:
                crop = getattr(item, "crop", None)
            try:
                total += int(getattr(crop, "nbytes", 0) or 0)
            except Exception:  # noqa: BLE001
                pass
        meta = fields.get("meta") or {}
        if isinstance(meta, dict):
            for clave in ("crop_bytes", "frame_bytes"):
                v = meta.get(clave)
                if isinstance(v, (bytes, bytearray)):
                    total += len(v)
                elif v is not None:
                    try:
                        total += int(getattr(v, "nbytes", 0) or 0)
                    except Exception:  # noqa: BLE001
                        pass
        obs = fields.get("obs")
        emb = getattr(obs, "embedding", None) if obs is not None else None
        if emb is not None:
            try:
                total += int(getattr(emb, "nbytes", 0) or 0)
            except Exception:  # noqa: BLE001
                pass
        return max(0, int(total))

    def _pending_bytes_locked(self) -> int:
        return sum(int(getattr(j, "bytes_estimado", 0) or 0)
                   for j in self._pending.values())

    def _sync_storage_locked(self, now: float | None = None) -> None:
        storage = getattr(self, "storage", None)
        if storage is None:
            return
        try:
            storage.registrar_cola(len(self._pending),
                                   self._pending_bytes_locked(),
                                   ahora=(self._now(now)
                                          if now is not None else None))
        except Exception:  # noqa: BLE001
            pass

    def _release_reserved_locked(self, job_or_eid) -> int:
        eid = (job_or_eid.evidence_id
               if hasattr(job_or_eid, "evidence_id")
               else str(job_or_eid))
        cantidad = int(self._reserved.pop(eid, 0) or 0)
        if hasattr(job_or_eid, "reserva_bytes"):
            try:
                job_or_eid.reserva_bytes = 0
            except Exception:  # noqa: BLE001
                pass
        if cantidad <= 0:
            return 0
        pres = getattr(self, "presupuesto", None)
        if pres is not None:
            try:
                pres.liberar(self.owner_id, "deferred", cantidad)
            except Exception:  # noqa: BLE001
                pass
        return cantidad

    def _nota_rechazo_encolar(self, cause: str) -> None:
        self._enqueue_rejected_causes[cause] = int(
            self._enqueue_rejected_causes.get(cause, 0)) + 1

    # -- encolar ---------------------------------------------------------

    def enqueue(self, request: Any = None, *, now: float | None = None,
                due_ts: float | None = None,
                priority: int | None = None,
                max_age_s: float | None = None,
                **kwargs) -> EnqueueResult:
        """Encola una petición; idempotente por ``generation:session_key``."""
        if request is None:
            # Permitir kwargs estilo RescueRequest.
            request = kwargs
        fields = _request_fields(request)
        generation = fields["generation"]
        session_key = fields["session_key"]
        with self._lock:
            current = self._now(now)
            if not generation or not session_key:
                return EnqueueResult(False, "bad_request")
            evidence_id = self.evidence_id(generation, session_key)
            if (evidence_id in self._pending or evidence_id in self._running
                    or evidence_id in self._terminal):
                self._counters["duplicates"] += 1
                return EnqueueResult(False, "duplicate_session")
            age_limit = (self.max_age_s if max_age_s is None
                         else max(0.0, float(max_age_s or 0.0)))
            ts = float(fields["ts"] or 0.0)
            if age_limit > 0.0 and ts > 0.0 and (current - ts) > age_limit:
                self._counters["rejected_ttl"] += 1
                return EnqueueResult(False, "ttl")
            # La cola limita los trabajos EN ESPERA; el único trabajador en
            # ejecución es un slot aparte (presupuesto separado de inferencia).
            if len(self._pending) >= self.max_queue:
                self._counters["dropped_full"] += 1
                return EnqueueResult(False, "queue_full")
            bytes_job = self._bytes_solicitud(fields)
            # 1) Protección de almacenamiento: disco/reserva, cola diferida
            #    bloqueada o presupuesto local de la categoría.
            storage = getattr(self, "storage", None)
            if storage is not None:
                self._sync_storage_locked(current)
                try:
                    chk = storage.puede_escribir(
                        bytes_job, categoria="deferred",
                        en_uso_bytes=self._pending_bytes_locked())
                except Exception:  # noqa: BLE001
                    chk = {"ok": False, "motivo": "storage_no_disponible"}
                if not chk.get("ok"):
                    motivo = str(chk.get("motivo") or "storage_rechazo")
                    self._counters["rejected_storage"] += 1
                    self._nota_rechazo_encolar(motivo)
                    return EnqueueResult(False, motivo)
            # 2) Presupuesto global F2 (compartido, categoría deferred).
            reservado = 0
            pres = getattr(self, "presupuesto", None)
            if pres is not None and bytes_job > 0:
                try:
                    r = pres.reservar(self.owner_id, "deferred", bytes_job,
                                      pid=self.pid)
                except Exception:  # noqa: BLE001
                    r = {"ok": False, "motivo": "error_presupuesto"}
                if not r.get("ok"):
                    self._counters["rejected_budget"] += 1
                    self._nota_rechazo_encolar("presupuesto_f2")
                    return EnqueueResult(False, "presupuesto_f2")
                reservado = bytes_job
            due = current if due_ts is None else max(0.0, float(due_ts))
            if due < current and due_ts is None:
                due = current
            expires = 0.0
            if age_limit > 0.0:
                expires = (ts + age_limit) if ts > 0.0 else (current + age_limit)
            self._seq += 1
            job = RescueJob(
                generation=generation, session_key=session_key,
                reason=normalize_reason(fields["reason"]),
                event_id=fields["event_id"], camera_id=fields["camera_id"],
                local_id=fields["local_id"], frame_idx=fields["frame_idx"],
                ts=ts, obs=fields["obs"], material=fields["material"],
                meta=fields["meta"], due_ts=due,
                priority=(self.priority if priority is None else int(priority)),
                attempts=0, max_attempts=self.max_attempts,
                enqueued_at=current, expires_at=expires, status="queued",
                seq=self._seq, bytes_estimado=bytes_job,
                reserva_bytes=reservado)
            self._pending[evidence_id] = job
            if reservado > 0:
                self._reserved[evidence_id] = reservado
            self._sync_storage_locked(current)
            self._counters["enqueued"] += 1
            return EnqueueResult(True, "queued", job)

    enqueue_request = enqueue
    add = enqueue

    # -- expiración / pop ------------------------------------------------

    def _expire_locked(self, now: float) -> list[RescueJob]:
        expired: list[RescueJob] = []
        for eid, job in list(self._pending.items()):
            if job.expires_at > 0.0 and now > job.expires_at:
                self._pending.pop(eid, None)
                self._release_reserved_locked(job)
                job.status = "deferred"
                job.last_error = "ttl"
                self._remember_terminal_locked(eid, "deferred")
                self._counters["expired"] += 1
                self._by_status["deferred"] += 1
                self._counters["completed"] += 1
                expired.append(job)
        if expired:
            self._expired_out.extend(expired)
            self._sync_storage_locked(now)
        return expired

    def drain_expired(self, now: float | None = None) -> list[RescueJob]:
        """Devuelve los trabajos pendientes caducados desde la última llamada."""
        with self._lock:
            self._expire_locked(self._now(now))
            out = list(self._expired_out)
            self._expired_out.clear()
            return out

    def pop(self, now: float | None = None, governor: Any = None,
            *, load_ok: bool = True,
            governor_ok: bool | None = None) -> RescueJob | None:
        """Saca el siguiente trabajo listo; respeta pausa, due_ts y TTL.

        ``governor_ok=True`` permite despachar una tarea para la que el
        planificador ya concedió un permiso acotado (p. ej. goteo en ALTO) sin
        que la cola vuelva a vetar por prioridad. La pausa manual sigue
        bloqueando y CRÍTICO no se desbloquea desde aquí.
        """
        with self._lock:
            current = self._now(now)
            if governor is not None:
                self.update_governor(governor, now=current)
            self._expire_locked(current)
            if not load_ok or self._manual_paused:
                return None
            if self._governor_paused and governor_ok is not True:
                return None
            ready = [
                j for j in self._pending.values()
                if float(j.due_ts or 0.0) <= current + 1e-9
            ]
            if not ready:
                return None
            ready.sort(key=lambda j: (int(j.priority), float(j.due_ts),
                                      int(j.seq)))
            job = ready[0]
            eid = job.evidence_id
            self._pending.pop(eid, None)
            job.attempts = int(job.attempts) + 1
            job.status = "running"
            self._running[eid] = job
            self._sync_storage_locked(current)
            return job

    pop_ready = pop

    # -- reintentos / cierre ---------------------------------------------

    def retry(self, job: RescueJob, *, now: float | None = None,
              delay_s: float = 0.0, error: str = "") -> bool:
        """Reencola un trabajo en ejecución si quedan intentos; acotado."""
        with self._lock:
            if int(job.attempts) >= int(job.max_attempts):
                return False
            eid = job.evidence_id
            if eid in self._running:
                self._running.pop(eid, None)
            if eid in self._pending:
                return False
            current = self._now(now)
            job.status = "queued"
            job.due_ts = current + max(0.0, float(delay_s or 0.0))
            job.last_error = str(error or "")
            self._pending[eid] = job
            self._sync_storage_locked(current)
            self._counters["retries"] += 1
            return True

    def _remember_terminal_locked(self, evidence_id: str, status: str) -> None:
        self._terminal[evidence_id] = str(status)
        self._terminal.move_to_end(evidence_id)
        while len(self._terminal) > self._max_terminal:
            self._terminal.popitem(last=False)

    def complete(self, job: RescueJob, status: str, cause: str = "", *,
                 now: float | None = None) -> bool:
        """Registra el estado terminal de un trabajo (matched/rejected/deferred)."""
        status = str(status or "rejected")
        if status not in ("matched", "rejected", "deferred"):
            status = "rejected"
        with self._lock:
            eid = job.evidence_id
            self._running.pop(eid, None)
            self._pending.pop(eid, None)
            self._release_reserved_locked(job)
            self._sync_storage_locked(now)
            job.status = status
            job.last_error = str(cause or "")
            if eid not in self._terminal:
                self._remember_terminal_locked(eid, status)
                self._by_status[status] = self._by_status.get(status, 0) + 1
                self._counters["completed"] += 1
                if status == "rejected":
                    c = str(cause or "exception")
                    self._rejected_causes[c] = int(
                        self._rejected_causes.get(c, 0)) + 1
                # Si el trabajo llevaba started marcado pero el worker no
                # registró el contador de métricas, éste es responsabilidad
                # del worker; la cola solo lleva su propio registro.
                return True
            return False

    finish = complete

    def cancel(self, evidence_id: str, *, cause: str = "cancelled",
               now: float | None = None, status: str = "deferred") -> bool:
        """Cancela un trabajo pendiente y lo cierra con resultado terminal.

        No interrumpe un trabajo ya en ejecución (el hilo lo termina y llama
        a ``complete``); para pendientes libera presupuesto y evita que se
        despache más tarde.
        """
        with self._lock:
            eid = str(evidence_id or "")
            job = self._pending.pop(eid, None)
            if job is None:
                return False
            self._release_reserved_locked(job)
            job.status = str(status or "deferred")
            job.last_error = str(cause or "cancelled")
            self._remember_terminal_locked(eid, job.status)
            st = job.status if job.status in ("matched", "rejected",
                                              "deferred") else "deferred"
            self._by_status[st] = self._by_status.get(st, 0) + 1
            self._counters["completed"] += 1
            self._counters["cancelled"] += 1
            if st == "rejected":
                self._rejected_causes[job.last_error] = int(
                    self._rejected_causes.get(job.last_error, 0)) + 1
            self._sync_storage_locked(self._now(now))
            return True

    cancel_job = cancel

    # -- consultas -------------------------------------------------------

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def running_count(self) -> int:
        with self._lock:
            return len(self._running)

    def pending_jobs(self) -> list[RescueJob]:
        with self._lock:
            return list(self._pending.values())

    def running_jobs(self) -> list[RescueJob]:
        with self._lock:
            return list(self._running.values())

    def terminal_status(self, evidence_id: str) -> str | None:
        with self._lock:
            return self._terminal.get(str(evidence_id))

    def clear(self) -> None:
        with self._lock:
            for job in list(self._pending.values()) + list(self._running.values()):
                self._release_reserved_locked(job)
            for eid in list(self._reserved):
                self._release_reserved_locked(eid)
            self._reserved.clear()
            self._pending.clear()
            self._running.clear()
            self._terminal.clear()
            self._expired_out.clear()
            self._sync_storage_locked(None)

    def stats(self) -> dict:
        with self._lock:
            return {
                "max_queue": self.max_queue,
                "max_attempts": self.max_attempts,
                "max_age_s": self.max_age_s,
                "pending": len(self._pending),
                "running": len(self._running),
                "size": len(self._pending) + len(self._running),
                "bytes": self._pending_bytes_locked(),
                "reservado_f2": sum(int(v) for v in self._reserved.values()),
                "storage": self.storage is not None,
                "presupuesto_f2": self.presupuesto is not None,
                "paused": self.paused,
                "pause_reason": self.pause_reason,
                "enqueued": self._counters["enqueued"],
                "completed": self._counters["completed"],
                "expired": self._counters["expired"],
                "duplicates": self._counters["duplicates"],
                "dropped_full": self._counters["dropped_full"],
                "rejected_ttl": self._counters["rejected_ttl"],
                "rejected_storage": self._counters["rejected_storage"],
                "rejected_budget": self._counters["rejected_budget"],
                "enqueue_rejected_causes": dict(
                    self._enqueue_rejected_causes),
                "retries": self._counters["retries"],
                "cancelled": self._counters["cancelled"],
                "pause_transitions": self._counters["pause_transitions"],
                "terminal": len(self._terminal),
                "by_status": dict(self._by_status),
                "rejected_causes": dict(self._rejected_causes),
            }
