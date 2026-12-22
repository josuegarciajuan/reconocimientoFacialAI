"""Leases de consumidor sobre un ``CameraRuntime`` compartido.

Un ``CameraRuntime`` (fuente + captura + planificador + proveedor + engine) es
UNICO por clave ``(scope, instance, camera_id, source_kind, provider, profile)``.
Cada consumidor que lo pide recibe una **lease** independiente:

* ``runtime_id`` identifica el motor compartido (``runtime.session_id``);
* ``lease_id`` identifica a cada consumidor;
* cerrar o expirar una lease no interrumpe las demas;
* el runtime se cierra limpiamente cuando desaparece su ultima lease
  (con un periodo de gracia opcional ``grace_s`` para reconexiones).

El reloj es inyectable (``clock_s``) para poder probar TTL/heartbeat/limpieza
sin ``sleep`` largos.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

DEFAULT_LEASE_TTL_S = 6.0
DEFAULT_HEARTBEAT_INTERVAL_S = 2.0
DEFAULT_GRACE_S = 5.0


@dataclass
class Lease:
    lease_id: str
    runtime_id: str
    key: tuple
    channel: str
    created_at_s: float
    last_heartbeat_s: float
    expires_at_s: float
    ttl_s: float
    heartbeat_interval_s: float

    def as_public_dict(self) -> dict:
        return {
            "lease_id": self.lease_id,
            "runtime_id": self.runtime_id,
            "channel": self.channel,
            "created_at_s": self.created_at_s,
            "last_heartbeat_s": self.last_heartbeat_s,
            "expires_at_s": self.expires_at_s,
            "ttl_s": self.ttl_s,
            "heartbeat_interval_s": self.heartbeat_interval_s,
        }


class LeaseManager:
    """Gestiona leases sobre un ``CameraRuntimePool`` (una lease por consumidor)."""

    def __init__(self, *, pool, ttl_s: float = DEFAULT_LEASE_TTL_S,
                 heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
                 grace_s: float = DEFAULT_GRACE_S,
                 clock_s: Optional[Callable[[], float]] = None,
                 on_close: Optional[Callable[[str], None]] = None,
                 on_revoke: Optional[Callable[["Lease"], None]] = None,
                 sweep_interval_s: float = 0.5,
                 max_leases: int = 0):
        self._pool = pool
        self.ttl_s = float(ttl_s)
        self.heartbeat_interval_s = float(heartbeat_interval_s)
        self.grace_s = max(0.0, float(grace_s))
        self._clock = clock_s or time.time
        self._on_close = on_close
        self._on_revoke = on_revoke
        self._lock = threading.RLock()
        self._leases: dict[str, Lease] = {}
        self._leases_by_runtime: dict[str, set[str]] = {}
        self._idle_since: dict[str, float] = {}
        self._sweep_interval_s = max(0.05, float(sweep_interval_s))
        self._max_leases = int(max_leases or 0)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- reloj ---------------------------------------------------------------
    def now(self) -> float:
        return float(self._clock())

    # -- adquisicion ---------------------------------------------------------
    def acquire(self, *, key: tuple, factory: Callable) -> tuple[Lease, object]:
        """Devuelve ``(lease, runtime)``; crea el runtime solo si es necesario.

        La adquisicion/creacion es atomica por clave (delegada al pool). El
        registro de la lease y la decision de retirar un runtime sin leases se
        serializan bajo el mismo lock, de modo que:
          * un runtime en cierre/retirado nunca recibe una lease nueva;
          * si la lease gana la carrera, el cierre no se inicia;
          * si el cierre gana, se reintenta y se crea/usa un runtime nuevo;
          * un runtime recien creado cuyo registro de lease falla no queda
            huerfano.
        """
        key = tuple(key)
        while True:
            runtime, created = self._pool.acquire_or_create_with_info(key, factory)
            retire: Optional[object] = None
            error: Optional[BaseException] = None
            with self._lock:
                # Nunca registrar una lease sobre un runtime en cierre o que ya
                # dejo de ser el vigente para la clave.
                if (runtime.closed or runtime.closing
                        or self._pool.get_by_key(key) is not runtime):
                    retry = True
                else:
                    retry = False
                    now = self.now()
                    if (self._max_leases
                            and len(self._active_leases_locked(now)) >= self._max_leases):
                        error = RuntimeError("CAPACITY_EXCEEDED: lease limit reached")
                        if created and not self._leases_by_runtime.get(runtime.session_id):
                            if runtime.begin_closing():
                                self._pool.remove_runtime(runtime)
                                retire = runtime
                    else:
                        try:
                            lease = Lease(
                                lease_id="lease-" + uuid.uuid4().hex[:16],
                                runtime_id=runtime.session_id,
                                key=key,
                                channel=runtime.channel,
                                created_at_s=now,
                                last_heartbeat_s=now,
                                expires_at_s=now + self.ttl_s,
                                ttl_s=self.ttl_s,
                                heartbeat_interval_s=self.heartbeat_interval_s,
                            )
                            self._leases[lease.lease_id] = lease
                            self._leases_by_runtime.setdefault(
                                lease.runtime_id, set()).add(lease.lease_id)
                            self._idle_since.pop(lease.runtime_id, None)
                        except BaseException as exc:  # noqa: BLE001
                            error = exc
                            if created and not self._leases_by_runtime.get(runtime.session_id):
                                if runtime.begin_closing():
                                    self._pool.remove_runtime(runtime)
                                    retire = runtime
                        else:
                            return lease, runtime
            if retry:
                continue
            if retire is not None:
                try:
                    retire.close()
                except Exception:  # noqa: BLE001
                    pass
            if error is not None:
                raise error

    # -- consulta ------------------------------------------------------------
    def get(self, lease_id: str) -> Optional[Lease]:
        with self._lock:
            return self._leases.get(str(lease_id))

    def active_lease(self, lease_id: str) -> Optional[Lease]:
        """Lease viva (no expirada) o None."""
        now = self.now()
        with self._lock:
            lease = self._leases.get(str(lease_id))
            if lease is None:
                return None
            if lease.expires_at_s <= now:
                return None
            return lease

    def leases(self) -> list[Lease]:
        with self._lock:
            return list(self._leases.values())

    def _active_leases_locked(self, now: float) -> list[Lease]:
        return [l for l in self._leases.values() if l.expires_at_s > now]

    def active_leases(self) -> list[Lease]:
        """Leases con semantica unica de actividad: existe y ``expires_at_s > now``.

        No depende de que el reaper haya limpiado fisicamente una lease vencida.
        """
        now = self.now()
        with self._lock:
            return self._active_leases_locked(now)

    def leases_for_runtime(self, runtime_id: str, *, active_only: bool = False) -> list[Lease]:
        now = self.now()
        with self._lock:
            ids = set(self._leases_by_runtime.get(str(runtime_id), set()))
            out = [self._leases[i] for i in ids if i in self._leases]
            if active_only:
                out = [l for l in out if l.expires_at_s > now]
            return out

    def lease_for_channel(self, channel: str, lease_id: Optional[str] = None) -> Optional[Lease]:
        now = self.now()
        with self._lock:
            for lease in self._leases.values():
                if lease.expires_at_s <= now:
                    continue
                if lease.channel != channel:
                    continue
                if lease_id is not None and lease.lease_id != str(lease_id):
                    continue
                return lease
            return None

    def active_runtime_ids(self) -> set[str]:
        with self._lock:
            return {rid for rid, ids in self._leases_by_runtime.items() if ids}

    # -- renovacion / ticket -------------------------------------------------
    def heartbeat(self, lease_id: str) -> Optional[Lease]:
        """Renueva la lease si sigue viva. Devuelve None si no existe o expiro."""
        now = self.now()
        with self._lock:
            lease = self._leases.get(str(lease_id))
            if lease is None or lease.expires_at_s <= now:
                return None
            lease.last_heartbeat_s = now
            lease.expires_at_s = now + lease.ttl_s
            return lease

    def ticket(self, lease_id: str) -> Optional[Lease]:
        now = self.now()
        with self._lock:
            lease = self._leases.get(str(lease_id))
            if lease is None or lease.expires_at_s <= now:
                return None
            return lease

    # -- liberacion ----------------------------------------------------------
    def _notify_revoke(self, lease: Lease) -> None:
        cb = self._on_revoke
        if cb is None:
            return
        try:
            cb(lease)
        except Exception:  # noqa: BLE001
            pass

    def release(self, lease_id: str) -> bool:
        """Libera la lease. Idempotente: liberar dos veces no falla.

        Si era la ultima lease del runtime, inicia su cierre limpio (inmediato
        cuando ``grace_s == 0``; si no, lo recoge ``sweep`` tras la gracia).
        Revoca las conexiones de ESA lease (nunca las de otras).
        """
        now = self.now()
        released: Optional[Lease] = None
        released_rid: Optional[str] = None
        with self._lock:
            lease = self._leases.pop(str(lease_id), None)
            if lease is None:
                return True
            released = lease
            live = self._leases_by_runtime.get(lease.runtime_id)
            if live is not None:
                live.discard(lease.lease_id)
                if not live:
                    self._leases_by_runtime.pop(lease.runtime_id, None)
                    self._idle_since[lease.runtime_id] = now
                    released_rid = lease.runtime_id
        if released is not None:
            self._notify_revoke(released)
        if released_rid is not None and self.grace_s <= 0:
            self._close_runtime_if_idle(released_rid, now)
        return True

    def _close_runtime_if_idle(self, runtime_id: str, now: float) -> Optional[object]:
        """Retira y cierra un runtime sin leases de forma atomica respecto de acquire.

        Bajo ``self._lock`` se comprueba que no quedan leases, se cumple la
        gracia y se marca el runtime como ``closing`` sacandolo del pool. Asi
        ninguna adquisicion puede registrar una lease sobre un runtime en cierre.
        ``runtime.close()`` se ejecuta FUERA del lock.
        """
        with self._lock:
            if self._leases_by_runtime.get(runtime_id):
                return None
            idle = self._idle_since.get(runtime_id)
            if idle is None:
                self._idle_since[runtime_id] = now
                idle = now
            if (now - idle) < self.grace_s:
                return None
            runtime = self._pool.get(runtime_id)
            self._idle_since.pop(runtime_id, None)
            if runtime is None:
                return None
            if not runtime.begin_closing():
                return None
            self._pool.remove_runtime(runtime)
        try:
            runtime.close()
        finally:
            if self._on_close is not None:
                try:
                    self._on_close(runtime_id)
                except Exception:  # noqa: BLE001
                    pass
        return runtime

    # -- recolecta de leases abandonadas ------------------------------------
    def sweep(self, now_s: Optional[float] = None) -> dict:
        """Expira leases vencidas y cierra runtimes sin leases tras la gracia."""
        now = self.now() if now_s is None else float(now_s)
        expired: list[str] = []
        expired_leases: list[Lease] = []
        with self._lock:
            for lease_id, lease in list(self._leases.items()):
                if lease.expires_at_s <= now:
                    expired.append(lease_id)
                    expired_leases.append(lease)
                    self._leases.pop(lease_id, None)
                    live = self._leases_by_runtime.get(lease.runtime_id)
                    if live is not None:
                        live.discard(lease_id)
                        if not live:
                            self._leases_by_runtime.pop(lease.runtime_id, None)
                            self._idle_since.setdefault(lease.runtime_id, now)
            idle_runtimes = [rid for rid in list(self._idle_since)
                             if not self._leases_by_runtime.get(rid)]
        # Revocar conexiones de leases expiradas (no bloquea la correccion: el
        # transporte valida vigencia en cada conexion sin depender del reaper).
        for lease in expired_leases:
            self._notify_revoke(lease)
        closed: list[str] = []
        for rid in idle_runtimes:
            runtime = self._close_runtime_if_idle(rid, now)
            if runtime is not None:
                closed.append(rid)
        return {"expired": expired, "closed_runtimes": closed}

    def start_reaper(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._reaper_loop,
                                            name="jv-lease-reaper", daemon=True)
            self._thread.start()

    def _reaper_loop(self) -> None:
        while not self._stop.wait(self._sweep_interval_s):
            try:
                self.sweep()
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None
        with self._lock:
            self._leases.clear()
            self._leases_by_runtime.clear()
            self._idle_since.clear()


__all__ = [
    "Lease", "LeaseManager",
    "DEFAULT_LEASE_TTL_S", "DEFAULT_HEARTBEAT_INTERVAL_S", "DEFAULT_GRACE_S",
]
