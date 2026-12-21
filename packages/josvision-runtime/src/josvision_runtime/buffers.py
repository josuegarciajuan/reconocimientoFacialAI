"""Memoria acotada del runtime: ultimo estado, historial temporal y eventos.

Tres mecanismos distintos (no se sustituyen entre si):

A. ``LatestSlot``      - estado actual: siempre el fotograma/resultado mas reciente.
B. ``FrameHistory``    - historial circular acotado por tiempo, numero y bytes.
C. ``EventChannel``    - canal de eventos confirmados: nunca se pierde uno en
                          silencio; si se desborda se notifica el hueco.

No existe ninguna cola sin limite: todas tienen tope explicito y contador de
elementos sustituidos o descartados.
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .timing import CoverageContract, CoverageEvaluation, FrameIdentity, evaluate_coverage


@dataclass(frozen=True)
class StoredFrame:
    identity: FrameIdentity
    payload: Optional[bytes]
    nbytes: int = 0

    @property
    def frame_id(self) -> str:
        return self.identity.frame_id


class LatestSlot:
    """Estado actual con una unica ranura. ``set`` devuelve lo que sustituye."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame: Optional[StoredFrame] = None
        self._set_at_us: Optional[int] = None
        self._replaced = 0
        self._sets = 0

    def set(self, frame: StoredFrame, now_us: int) -> Optional[StoredFrame]:
        with self._cond:
            prev = self._frame
            if prev is not None:
                self._replaced += 1
            self._frame = frame
            self._set_at_us = int(now_us)
            self._sets += 1
            self._cond.notify_all()
            return prev

    def get(self) -> Optional[StoredFrame]:
        with self._cond:
            return self._frame

    def get_with_age(self, now_us: int) -> tuple[Optional[StoredFrame], Optional[int]]:
        with self._cond:
            if self._frame is None or self._set_at_us is None:
                return None, None
            age = max(0, int(now_us) - self._set_at_us)
            return self._frame, age

    def wait_newer(self, after_seq: Optional[int], *, timeout_s: float,
                   generation: Optional[int] = None) -> Optional[StoredFrame]:
        """Espera a un fotograma con ``seq > after_seq`` (o generacion distinta).

        Si la generacion cambio, devuelve de inmediato el fotograma actual: una
        espera con ``after`` de una generacion anterior nunca queda colgada.
        """
        deadline = None
        with self._cond:
            if self._frame is not None and self._is_newer(self._frame, after_seq, generation):
                return self._frame
            self._cond.wait(timeout=max(0.0, float(timeout_s)))
            if self._frame is not None and self._is_newer(self._frame, after_seq, generation):
                return self._frame
            return None

    @staticmethod
    def _is_newer(frame: StoredFrame, after_seq: Optional[int], generation: Optional[int]) -> bool:
        if after_seq is None:
            return True
        if generation is not None and frame.identity.generation != generation:
            return True
        return frame.identity.seq > after_seq

    def stats(self) -> dict:
        with self._cond:
            return {"sets": self._sets, "replaced": self._replaced,
                    "has_frame": self._frame is not None,
                    "seq": self._frame.identity.seq if self._frame else None,
                    "generation": self._frame.identity.generation if self._frame else None}

    def clear(self) -> None:
        with self._cond:
            self._frame = None
            self._set_at_us = None


class FrameHistory:
    """Historial circular de fotogramas con tres topes simultaneos: tiempo, numero y bytes."""

    def __init__(self, *, max_age_us: int = 2_000_000, max_count: int = 32,
                 max_bytes: int = 8 * 1024 * 1024):
        if max_age_us <= 0 or max_count <= 0 or max_bytes <= 0:
            raise ValueError("FrameHistory: limites deben ser positivos")
        self.max_age_us = int(max_age_us)
        self.max_count = int(max_count)
        self.max_bytes = int(max_bytes)
        self._items: deque = deque()
        self._bytes = 0
        self._evicted_age = 0
        self._evicted_count = 0
        self._evicted_bytes = 0
        self._rejected = 0
        self._lock = threading.Lock()

    def add(self, frame: StoredFrame, now_us: Optional[int] = None) -> int:
        """Anade un fotograma. Devuelve cuantos se evictaron. ``now_us`` = reloj de recepcion."""
        with self._lock:
            nbytes = frame.nbytes if frame.nbytes else (len(frame.payload) if frame.payload else 0)
            if nbytes > self.max_bytes:
                self._rejected += 1
                return 0
            # Orden temporal por secuencia dentro de la generacion; se rechaza duplicado exacto.
            for existing, _b in self._items:
                if existing.identity.frame_id == frame.identity.frame_id:
                    self._rejected += 1
                    return 0
            self._items.append((frame, nbytes))
            self._bytes += nbytes
            evicted = 0
            now = int(now_us) if now_us is not None else None
            while self._items:
                frame0, b0 = self._items[0]
                # ancho de tiempo: se mide con el reloj de RECEPCION del propio historial
                too_old = (now is not None and
                           max(0, now - frame0.identity.t_recv_us) > self.max_age_us)
                if too_old:
                    self._items.popleft()
                    self._bytes -= b0
                    self._evicted_age += 1
                    evicted += 1
                    continue
                break
            while len(self._items) > self.max_count:
                _f, b0 = self._items.popleft()
                self._bytes -= b0
                self._evicted_count += 1
                evicted += 1
            while self._bytes > self.max_bytes and self._items:
                _f, b0 = self._items.popleft()
                self._bytes -= b0
                self._evicted_bytes += 1
                evicted += 1
            return evicted

    def frames(self) -> list[StoredFrame]:
        with self._lock:
            return [f for f, _ in self._items]

    def current_seq(self, generation: int) -> Optional[int]:
        with self._lock:
            for f, _ in reversed(self._items):
                if f.identity.generation == generation:
                    return f.identity.seq
            return None

    def purge_generation(self, generation: int) -> int:
        """Elimina fotogramas de generaciones anteriores a ``generation``."""
        with self._lock:
            keep = deque()
            removed = 0
            for f, b in self._items:
                if f.identity.generation < generation:
                    self._bytes -= b
                    removed += 1
                else:
                    keep.append((f, b))
            self._items = keep
            return removed

    def stats(self) -> dict:
        with self._lock:
            return {
                "count": len(self._items), "bytes": self._bytes,
                "max_count": self.max_count, "max_bytes": self.max_bytes,
                "max_age_us": self.max_age_us,
                "evicted_age": self._evicted_age, "evicted_count": self._evicted_count,
                "evicted_bytes": self._evicted_bytes, "rejected": self._rejected,
            }

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


class ObservationHistory:
    """Historial temporal de OBSERVACIONES (no de imagenes) con cobertura evaluable.

    Es lo que se conserva para velocidades, trayectorias, gestos y acciones:
    ligeras, ordenadas por tiempo de ORIGEN real y acotadas por tiempo/numero.
    """

    def __init__(self, *, max_age_us: int = 10_000_000, max_count: int = 4096,
                 max_bytes: int = 4 * 1024 * 1024):
        self.max_age_us = int(max_age_us)
        self.max_count = int(max_count)
        self.max_bytes = int(max_bytes)
        self._items: list[dict] = []
        self._ids: set = set()
        self._bytes = 0
        self._evicted = 0
        self._rejected = 0
        self._dropped_intermediate = 0
        self._lock = threading.Lock()

    def add(self, item: dict, now_us: Optional[int] = None) -> bool:
        """Anade una observacion con ``obs_id`` y ``t_origin_us`` (mismo reloj).

        Una observacion antigua (fuera de orden) se inserta en su sitio temporal;
        nunca rejuvenece el estado ni altera episodios ya cerrados.
        """
        obs_id = item.get("obs_id")
        t = item.get("t_origin_us")
        if not obs_id or not isinstance(t, int) or isinstance(t, bool) or t < 0:
            self._rejected += 1
            return False
        size = int(item.get("_size") or len(str(item)))
        with self._lock:
            if obs_id in self._ids:
                self._rejected += 1
                return False
            if size > self.max_bytes:
                self._rejected += 1
                return False
            # insercion ordenada por tiempo de origen (bisect manual sobre listas cortas)
            lo, hi = 0, len(self._items)
            while lo < hi:
                mid = (lo + hi) // 2
                if self._items[mid]["t_origin_us"] <= t:
                    lo = mid + 1
                else:
                    hi = mid
            self._items.insert(lo, item)
            self._ids.add(obs_id)
            self._bytes += size
            now = int(now_us) if now_us is not None else None
            while self._items and now is not None and now - self._items[0]["t_origin_us"] > self.max_age_us:
                old = self._items.pop(0)
                self._ids.discard(old.get("obs_id"))
                self._bytes -= int(old.get("_size") or len(str(old)))
                self._evicted += 1
            while len(self._items) > self.max_count:
                old = self._items.pop(0)
                self._ids.discard(old.get("obs_id"))
                self._bytes -= int(old.get("_size") or len(str(old)))
                self._evicted += 1
            while self._bytes > self.max_bytes and self._items:
                old = self._items.pop(0)
                self._ids.discard(old.get("obs_id"))
                self._bytes -= int(old.get("_size") or len(str(old)))
                self._evicted += 1
            return True

    def remove_between(self, t0_us: int, t1_us: int) -> int:
        """Borra observaciones en un intervalo (simula perdida de evidencia)."""
        with self._lock:
            before = len(self._items)
            keep = []
            for it in self._items:
                t = it["t_origin_us"]
                if int(t0_us) <= t <= int(t1_us):
                    self._ids.discard(it.get("obs_id"))
                    self._bytes -= int(it.get("_size") or len(str(it)))
                    continue
                keep.append(it)
            self._items = keep
            self._dropped_intermediate += before - len(keep)
            return before - len(keep)

    def times(self) -> list[int]:
        with self._lock:
            return [it["t_origin_us"] for it in self._items]

    def items(self) -> list[dict]:
        with self._lock:
            return list(self._items)

    def window(self, *, start_us: Optional[int] = None, end_us: Optional[int] = None) -> list[dict]:
        with self._lock:
            out = []
            for it in self._items:
                t = it["t_origin_us"]
                if start_us is not None and t < start_us:
                    continue
                if end_us is not None and t > end_us:
                    continue
                out.append(it)
            return out

    def coverage(self, contract: CoverageContract, *, now_us: int, **kw) -> CoverageEvaluation:
        return evaluate_coverage(contract, self.times(), now_us=now_us, **kw)

    def max_gap_us(self) -> Optional[int]:
        ts = self.times()
        if len(ts) < 2:
            return None
        return max(ts[i + 1] - ts[i] for i in range(len(ts) - 1))

    def stats(self) -> dict:
        with self._lock:
            return {"count": len(self._items), "bytes": self._bytes,
                    "max_count": self.max_count, "max_bytes": self.max_bytes,
                    "max_age_us": self.max_age_us, "evicted": self._evicted,
                    "rejected": self._rejected,
                    "dropped_intermediate": self._dropped_intermediate}


class EventChannel:
    """Canal acotado de eventos confirmados con notificacion explicita de huecos.

    Politica: si el canal esta lleno se descarta el evento MAS ANTIGUO y se
    incrementa ``pending_gap``. El consumidor recibe ese hueco en la siguiente
    lectura (``gap``) y debe reaccionar (p. ej. pedir replay). Un evento
    confirmado JAMAS desaparece sin dejar rastro.
    """

    def __init__(self, *, max_events: int = 256):
        if max_events <= 0:
            raise ValueError("EventChannel: max_events debe ser positivo")
        self.max_events = int(max_events)
        self._q: deque = deque()
        self._ids: set = set()
        self._seen_order: deque = deque()
        self._seen: set = set()
        self._duplicates = 0
        self._dropped = 0
        self._pending_gap = 0
        self._gap_from: Optional[str] = None
        self._recovery_required = False
        self._delivered = 0
        self._lock = threading.Lock()

    def publish(self, event: dict) -> bool:
        """Publica un evento con ``event_id`` y ``at_us``. Devuelve True si se encolo."""
        eid = event.get("event_id")
        if not eid:
            raise ValueError("evento sin event_id estable")
        with self._lock:
            if eid in self._ids or eid in self._seen:
                self._duplicates += 1
                return False
            if len(self._q) >= self.max_events:
                old = self._q.popleft()
                self._ids.discard(old.get("event_id"))
                self._dropped += 1
                self._pending_gap += 1
                if self._gap_from is None:
                    self._gap_from = old.get("event_id")
                self._recovery_required = True
            # orden temporal estable: insercion al final (los eventos llegan en orden de confirmacion)
            self._q.append(event)
            self._ids.add(eid)
            self._remember_locked(eid)
            return True

    def _remember_locked(self, eid: str) -> None:
        self._seen.add(eid)
        self._seen_order.append(eid)
        while len(self._seen_order) > max(1024, self.max_events * 4):
            old = self._seen_order.popleft()
            if old not in self._ids:
                self._seen.discard(old)

    def poll(self, max_n: int = 64) -> tuple[list[dict], dict]:
        """Lee hasta ``max_n`` eventos y el estado del hueco pendiente."""
        with self._lock:
            out = []
            while self._q and len(out) < max_n:
                ev = self._q.popleft()
                self._ids.discard(ev.get("event_id"))
                out.append(ev)
            self._delivered += len(out)
            gap = {
                "dropped": self._pending_gap,
                "from_event_id": self._gap_from,
                "recovery_required": self._recovery_required,
                "first_event_id": out[0].get("event_id") if out else None,
            }
            return out, gap

    def recover(self) -> int:
        """El consumidor confirma que ha asumido el hueco (o se ha recuperado por replay)."""
        with self._lock:
            n = self._pending_gap
            self._pending_gap = 0
            self._gap_from = None
            self._recovery_required = False
            return n

    def pending(self) -> int:
        with self._lock:
            return len(self._q)

    def stats(self) -> dict:
        with self._lock:
            return {"pending": len(self._q), "max_events": self.max_events,
                    "dropped": self._dropped, "pending_gap": self._pending_gap,
                    "recovery_required": self._recovery_required,
                    "duplicates": self._duplicates, "delivered": self._delivered}


class BoundedMailbox:
    """Buzon acotado con politica 'el mas reciente gana' para productor/consumidor.

    ``put`` nunca bloquea ni crece: si el buzon tiene ``maxsize`` elementos, el
    mas antiguo se descarta y se cuenta en ``replaced``. Es la garantia de que un
    consumidor lento no crea una cola de segundos en la captura.
    """

    def __init__(self, *, maxsize: int = 4):
        if maxsize <= 0:
            raise ValueError("BoundedMailbox: maxsize debe ser positivo")
        self.maxsize = int(maxsize)
        self._q: deque = deque()
        self._cond = threading.Condition()
        self._replaced = 0
        self._puts = 0
        self._closed = False

    def put(self, item) -> None:
        with self._cond:
            self._puts += 1
            if len(self._q) >= self.maxsize:
                self._q.popleft()
                self._replaced += 1
            self._q.append(item)
            self._cond.notify()

    def get(self, timeout_s: float = 0.1):
        with self._cond:
            if not self._q and not self._closed:
                self._cond.wait(timeout=max(0.0, float(timeout_s)))
            if self._q:
                return self._q.popleft()
            return None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def qsize(self) -> int:
        with self._cond:
            return len(self._q)

    def stats(self) -> dict:
        with self._cond:
            return {"qsize": len(self._q), "maxsize": self.maxsize,
                    "replaced": self._replaced, "puts": self._puts, "closed": self._closed}
