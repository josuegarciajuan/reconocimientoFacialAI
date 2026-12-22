"""Planificador multicamara de percepcion.

Controla fuentes activas, trabajadores de inferencia, frecuencia objetivo/minima
por camara, plazos, deduplicacion de inferencias y saturacion. Propiedades:

* Una camara nunca monopoliza a las demas: el despacho es por urgencia
  (tiempo transcurrido / intervalo objetivo) y cada camara tiene como maximo una
  inferencia en curso.
* El mismo fotograma no se infiere dos veces para consumidores compatibles
  (deduplicacion por ``(provider_key, frame_id)``).
* La cola por camara conserva como maximo un fotograma pendiente: si llega uno
  nuevo antes de despacharse, el anterior se cuenta como descartado.
* Si no hay capacidad, se descarta trabajo vencido y se declara la saturacion;
  nunca se acumula trabajo historico ni se reduce en silencio la frecuencia
  minima exigida por el perfil (se informa del deficit).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from .inference import InferenceOutcome, PoseProvider, ProviderError
from .sources import LocalClock
from .timing import FrameIdentity, US_PER_S


@dataclass
class CameraPolicy:
    camera_key: tuple
    provider_key: str
    profile_id: str
    target_fps: float
    min_fps: float
    deadline_ms: float
    priority: int = 50


@dataclass
class _Pending:
    identity: FrameIdentity
    payload: bytes
    fmt: str
    width: int
    height: int
    provider_key: str
    enqueued_us: int
    deadline_us: int


@dataclass
class _CamStats:
    submitted: int = 0
    queued: int = 0
    scheduled: int = 0
    completed: int = 0
    failed: int = 0
    replaced_older: int = 0
    dropped_expired: int = 0
    rate_limited: int = 0
    overload_rejected: int = 0
    dedup: int = 0
    last_dispatch_us: Optional[int] = None
    last_completed_us: Optional[int] = None
    completed_times: deque = None

    def __post_init__(self):
        if self.completed_times is None:
            self.completed_times = deque()


class PerceptionScheduler:
    def __init__(self, providers: dict[str, PoseProvider], *, clock: Optional[LocalClock] = None,
                 workers: int = 1, on_result: Optional[Callable[[InferenceOutcome], None]] = None,
                 on_error: Optional[Callable[[FrameIdentity, str], None]] = None,
                 on_dispatch: Optional[Callable[[FrameIdentity], None]] = None,
                 on_dropped: Optional[Callable[[FrameIdentity, str, bool], None]] = None,
                 dedup_memory: int = 512, fps_window_s: float = 2.0):
        if workers < 1:
            raise ValueError("workers debe ser >= 1")
        self.providers = dict(providers)
        self.clock = clock or LocalClock()
        self.workers = int(workers)
        self.on_result = on_result
        self.on_error = on_error
        self.on_dispatch = on_dispatch
        self.on_dropped = on_dropped
        self.dedup_memory = int(dedup_memory)
        self.fps_window_us = int(fps_window_s * US_PER_S)
        self._cond = threading.Condition()
        self._policies: dict[tuple, CameraPolicy] = {}
        self._pending: dict[tuple, _Pending] = {}
        self._stats: dict[tuple, _CamStats] = {}
        self._inflight: dict[tuple, int] = {}
        self._last_dispatch: dict[tuple, int] = {}
        self._seen: dict[str, deque] = {}
        self._seen_set: dict[str, set] = {}
        self._drop_events: deque = deque()
        self._replace_events: deque = deque()
        self._overload_rejections = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._inference_times: dict[str, deque] = {}
        self._started = False

    # -- registro de camaras -------------------------------------------------
    def register_camera(self, scope: str, camera_id: str, session_id: str, *,
                        provider_key: str, profile: dict) -> CameraPolicy:
        if provider_key not in self.providers:
            raise ProviderError(f"proveedor no registrado en el planificador: {provider_key}")
        key = (scope, camera_id, session_id)
        p95 = profile.get("max_p95_ms")
        # El plazo de descarte por frescura es ``max_age_ms`` (caducidad real del
        # fotograma), NO el objetivo p95 del perfil. El p95 es una meta de
        # rendimiento que se evalua en el veredicto; usarlo como deadline hacia
        # que un resultado valido se descartara y la imagen se congelara.
        freshness_ms = profile.get("max_age_ms")
        deadline_ms = float(freshness_ms) if freshness_ms else float(p95 or 300.0)
        policy = CameraPolicy(
            camera_key=key, provider_key=provider_key, profile_id=str(profile.get("id", "")),
            target_fps=float(profile.get("perception_fps_target", 15.0)),
            min_fps=float(profile.get("perception_fps_min", 1.0)),
            deadline_ms=deadline_ms, priority=int(profile.get("priority", 50)),
        )
        with self._cond:
            self._policies[key] = policy
            self._stats.setdefault(key, _CamStats())
            self._inflight.setdefault(key, 0)
            self._last_dispatch.setdefault(key, 0)
        return policy

    def policy_for(self, source_key: tuple) -> Optional[CameraPolicy]:
        return self._policies.get(source_key)

    # -- ciclo ---------------------------------------------------------------
    def start(self) -> None:
        with self._cond:
            if self._started:
                return
            self._started = True
            self._stop.clear()
            for i in range(self.workers):
                t = threading.Thread(target=self._worker, name=f"jv-infer-{i}", daemon=True)
                t.start()
                self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=3.0)
        self._threads.clear()
        with self._cond:
            self._started = False

    # -- entrada de fotogramas ----------------------------------------------
    def _dedup_check_and_add(self, provider_key: str, frame_id: str) -> bool:
        """True si el fotograma ya se infirio/solicito para este proveedor."""
        seen = self._seen[provider_key]
        if frame_id in self._seen_set[provider_key]:
            return True
        seen.append(frame_id)
        self._seen_set[provider_key].add(frame_id)
        while len(seen) > self.dedup_memory:
            old = seen.popleft()
            self._seen_set[provider_key].discard(old)
        return False

    def submit(self, identity: FrameIdentity, payload: bytes, fmt: str, width: int, height: int,
               provider_key: Optional[str] = None) -> str:
        """Encola un fotograma. Devuelve el estado de la decision (``queued``, ...)."""
        key = identity.source_key
        dropped: Optional[tuple[FrameIdentity, str, bool]] = None
        status = "queued"
        with self._cond:
            policy = self._policies.get(key)
            st = self._stats.setdefault(key, _CamStats())
            st.submitted += 1
            if policy is None:
                st.overload_rejected += 1
                status = "not_registered"
            else:
                pk = provider_key or policy.provider_key
                self._seen.setdefault(pk, deque())
                self._seen_set.setdefault(pk, set())
                if self._dedup_check_and_add(pk, identity.frame_id):
                    st.dedup += 1
                    return "dedup"
                now = self.clock.now_us()
                deadline_us = int(identity.t_recv_us + policy.deadline_ms * 1000)
                if payload is None:
                    st.overload_rejected += 1
                    status = "no_payload"
                elif now > deadline_us:
                    st.dropped_expired += 1
                    self._note_drop_locked(now)
                    status = "expired_before_queue"
                else:
                    prev = self._pending.get(key)
                    if prev is not None:
                        same_generation = prev.identity.generation == identity.generation
                        if same_generation and identity.seq <= prev.identity.seq:
                            st.replaced_older += 1
                            status = "superseded"
                        else:
                            st.replaced_older += 1  # el pendiente anterior se descarta
                            status = "queued_replaced"
                            # La sustitucion por politica latest NO es saturacion por si sola;
                            # se usa junto al FPS logrado para declarar sobrecarga real.
                            self._replace_events.append(now)
                            while self._replace_events and self._replace_events[0] < now - 2 * US_PER_S:
                                self._replace_events.popleft()
                    if status in ("queued", "queued_replaced"):
                        self._pending[key] = _Pending(
                            identity=identity, payload=payload, fmt=fmt, width=width, height=height,
                            provider_key=pk, enqueued_us=now, deadline_us=deadline_us)
                        st.queued += 1
                        self._cond.notify_all()
        if dropped is not None and self.on_dropped is not None:
            try:
                self.on_dropped(*dropped)
            except Exception:  # noqa: BLE001
                pass
        return status

    def _note_drop_locked(self, now_us: int) -> None:
        self._drop_events.append(int(now_us))
        cutoff = int(now_us) - 2 * US_PER_S
        while self._drop_events and self._drop_events[0] < cutoff:
            self._drop_events.popleft()

    # -- despacho ------------------------------------------------------------
    def _pick_locked(self, now_us: int):
        best_key = None
        best_urgency = -1.0
        for key, task in self._pending.items():
            policy = self._policies.get(key)
            if policy is None:
                continue
            if self._inflight.get(key, 0) >= 1:
                continue
            interval = 1e6 / max(policy.target_fps, 1e-3)
            since = now_us - self._last_dispatch.get(key, 0)
            urgency = since / interval
            if since < interval:
                # se admite despachar antes solo si la camara esta por debajo de su minimo
                st = self._stats.get(key)
                achieved = self._achieved_fps_locked(key, now_us)
                if achieved is not None and achieved >= policy.min_fps:
                    continue
                if achieved is None and self._last_dispatch.get(key, 0) > 0:
                    continue
            if policy.min_fps > 0:
                achieved = self._achieved_fps_locked(key, now_us)
                if achieved is None or achieved < policy.min_fps:
                    urgency += 1000.0
            urgency += policy.priority * 1e-6
            if urgency > best_urgency:
                best_urgency = urgency
                best_key = key
        if best_key is None:
            return None
        return best_key, self._pending.get(best_key)

    def _worker(self) -> None:
        while not self._stop.is_set():
            task = None
            key = None
            expired_task = None
            with self._cond:
                now = self.clock.now_us()
                picked = self._pick_locked(now)
                if picked is None:
                    self._cond.wait(timeout=0.01)
                    continue
                key, task = picked
                self._pending.pop(key, None)
                if now > task.deadline_us:
                    st = self._stats[key]
                    st.dropped_expired += 1
                    self._note_drop_locked(now)
                    expired_task = task
                else:
                    self._inflight[key] = self._inflight.get(key, 0) + 1
                    self._last_dispatch[key] = now
                    self._stats[key].scheduled += 1
            if expired_task is not None:
                if self.on_dropped is not None:
                    try:
                        self.on_dropped(expired_task.identity, "expired_in_queue", True)
                    except Exception:  # noqa: BLE001
                        pass
                continue
            if self.on_dispatch is not None:
                try:
                    self.on_dispatch(task.identity)
                except Exception:  # noqa: BLE001
                    pass
            provider = self.providers.get(task.provider_key)
            started = self.clock.now_us()
            try:
                if provider is None:
                    raise ProviderError(f"proveedor ausente: {task.provider_key}")
                pose = provider.infer(task.payload, task.width, task.height, task.fmt)
                completed = self.clock.now_us()
                outcome = InferenceOutcome(
                    frame_id=task.identity.frame_id, scope=task.identity.scope,
                    camera_id=task.identity.camera_id, session_id=task.identity.session_id,
                    generation=task.identity.generation, seq=task.identity.seq,
                    t_origin_us=task.identity.t_origin_us,
                    origin_clock=task.identity.origin_clock,
                    t_recv_us=task.identity.t_recv_us,
                    recv_clock=task.identity.recv_clock, pose=pose,
                    inference_started_us=started, inference_completed_us=completed,
                    provider_key=task.provider_key)
                with self._cond:
                    st = self._stats[key]
                    st.completed += 1
                    st.last_completed_us = completed
                    st.completed_times.append(completed)
                    self._trim_locked(st, completed)
                    self._inference_times.setdefault(task.provider_key, deque()).append(
                        (completed - started) / 1000.0)
                    if len(self._inference_times[task.provider_key]) > 1024:
                        self._inference_times[task.provider_key].popleft()
                if self.on_result is not None:
                    self.on_result(outcome)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", type(exc).__name__)
                with self._cond:
                    st = self._stats[key]
                    st.failed += 1
                if self.on_error is not None:
                    try:
                        self.on_error(task.identity, str(code))
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                with self._cond:
                    self._inflight[key] = max(0, self._inflight.get(key, 1) - 1)
                    self._cond.notify_all()

    def _trim_locked(self, st: _CamStats, now_us: int) -> None:
        cutoff = now_us - self.fps_window_us
        while st.completed_times and st.completed_times[0] < cutoff:
            st.completed_times.popleft()

    def _achieved_fps_locked(self, key: tuple, now_us: int) -> Optional[float]:
        st = self._stats.get(key)
        if st is None:
            return None
        times = st.completed_times
        if len(times) < 2:
            return None
        span = times[-1] - times[0]
        if span <= 0:
            return None
        return round((len(times) - 1) / (span / US_PER_S), 3)

    # -- diagnostico ---------------------------------------------------------
    def is_saturated(self) -> bool:
        """Saturacion real: plazos vencidos, rechazos o demanda que supera la capacidad.

        Sustituir el pendiente por el fotograma mas reciente es la politica normal
        de ultimo estado; solo cuenta como saturacion si ademas no se alcanza el
        minimo del perfil.
        """
        with self._cond:
            now = self.clock.now_us()
            cutoff = now - 2 * US_PER_S
            if any(t >= cutoff for t in self._drop_events):
                return True
            replacements = sum(1 for t in self._replace_events if t >= cutoff)
            if replacements < 3:
                return False
            for key, policy in self._policies.items():
                achieved = self._achieved_fps_locked(key, now)
                if achieved is not None and policy.min_fps > 0 and achieved < policy.min_fps:
                    return True
            return False

    def stats(self) -> dict:
        with self._cond:
            now = self.clock.now_us()
            cams = {}
            for key, st in self._stats.items():
                policy = self._policies.get(key)
                name = ":".join(key)
                achieved = self._achieved_fps_locked(key, now)
                self._trim_locked(st, now)
                cams[name] = {
                    "provider_key": policy.provider_key if policy else None,
                    "profile_id": policy.profile_id if policy else None,
                    "target_fps": policy.target_fps if policy else None,
                    "min_fps": policy.min_fps if policy else None,
                    "submitted": st.submitted, "queued": st.queued, "scheduled": st.scheduled,
                    "completed": st.completed, "failed": st.failed,
                    "replaced_older": st.replaced_older, "dropped_expired": st.dropped_expired,
                    "rate_limited": st.rate_limited, "overload_rejected": st.overload_rejected,
                    "dedup": st.dedup, "inflight": self._inflight.get(key, 0),
                    "pending": 1 if key in self._pending else 0,
                    "achieved_fps": achieved,
                    "meets_min_fps": (achieved is not None and policy is not None
                                      and achieved >= policy.min_fps),
                }
            times = []
            for dq in self._inference_times.values():
                times.extend(dq)
            times.sort()
            p50 = times[len(times) // 2] if times else None
            p95 = times[min(len(times) - 1, int(round(0.95 * (len(times) - 1))))] if times else None
            return {
                "workers": self.workers, "cameras": cams,
                "pending_total": len(self._pending),
                "inflight_total": sum(self._inflight.values()),
                "saturation": self.is_saturated(),
                "overload_rejections": self._overload_rejections,
                "inference_p50_ms": round(p50, 3) if p50 is not None else None,
                "inference_p95_ms": round(p95, 3) if p95 is not None else None,
                "inference_samples": len(times),
            }
