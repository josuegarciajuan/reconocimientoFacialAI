"""Runtime de camara compartido (fuente + captura + planificador + modelo).

Un ``CameraRuntime`` agrupa TODO lo costoso de una camara: la conexion a la
fuente, el bucle de captura, el planificador, el proveedor de inferencia
(MediaPipe/ONNX/simulado) y el ``RealtimeEngine``. Es independiente del modelo
de camara y de la fuente: sirve igual para webcam, camara IP, MJPEG, RTSP, USB,
archivo, multicamara o futuras fuentes moviles.

Las peticiones de sesion de los consumidores se deduplican por una clave
generica::

    (scope, instance, camera_id, source_kind, provider, profile)

Dos peticiones que coincidan en esa clave comparten el MISMO runtime (una sola
conexion a la camara, un solo planificador y una sola instancia del modelo).
No se crean motores duplicados para la misma camara.

El pool opcionalmente recolecta runtimes sin consumidores (``consumers_ttl_s``)
para que un navegador que se cierra sin enviar DELETE no deje sesiones abiertas.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Callable, Optional

from .engine import EngineConfig, RealtimeEngine

# Nombre canonico del proveedor para construir la clave compartida sin tener
# que instanciar (ni cargar el modelo) cuando ya existe un runtime.
_PROVIDER_CANONICAL = {
    "simulated": "simulated-pose",
    "simulated-pose": "simulated-pose",
    "auto": "mediapipe-pose-server",
    "real": "mediapipe-pose-server",
    "mediapipe": "mediapipe-pose-server",
    "onnx": "rtmpose-onnx",
    "rtmpose": "rtmpose-onnx",
}


def canonical_provider_name(provider_kind: str) -> str:
    """Nombre canonico del proveedor a partir del ``provider_kind`` de la API."""
    kind = str(provider_kind or "auto").strip().lower()
    return _PROVIDER_CANONICAL.get(kind, kind)


def make_runtime_key(*, scope: str, instance: str, camera_id: str,
                     source_kind: str, provider: str, profile: str) -> tuple:
    """Clave generica e independiente del modelo de camara."""
    return (
        str(scope),
        str(instance or scope),
        str(camera_id),
        str(source_kind),
        str(provider),
        str(profile),
    )


class CameraRuntime:
    """Un unico motor por camara, compartido por todas sus sesiones/consumidores."""

    def __init__(self, *, key: tuple, session_id: str, channel: str,
                 engine: RealtimeEngine, source, provider, clock,
                 scope: str, instance: str, camera_id: str, camera: dict,
                 source_kind: str, source_real: bool, profile: dict,
                 provider_info: dict, revision: str, transport=None,
                 consumers_ttl_s: Optional[float] = None,
                 startup_ttl_s: Optional[float] = None):
        self.key = tuple(key)
        self.session_id = str(session_id)
        self.channel = str(channel)
        self.engine = engine
        self.source = source
        self.provider = provider
        self.clock = clock
        self.scope = str(scope)
        self.instance = str(instance or scope)
        self.camera_id = str(camera_id)
        self.camera = dict(camera or {})
        self.source_kind = str(source_kind)
        self.source_real = bool(source_real)
        self.profile = profile
        self.profile_id = str(profile.get("id", ""))
        self.profile_version = str(profile.get("version", ""))
        self.provider_info = dict(provider_info or {})
        self.revision = str(revision or "")
        self.transport = transport
        self.started_at_s = time.time()
        # Estado de ciclo de vida explicito y atomico:
        #   running -> closing (retirado del pool, sin admision de leases) -> closed
        self.closed = False
        self.closing = False
        self._close_started = False
        self.consumers_ttl_s = consumers_ttl_s
        self.startup_ttl_s = startup_ttl_s
        self._started = False
        self._lock = threading.RLock()
        self._had_subscribers = False
        self._last_subscriber_s: Optional[float] = None

    # -- fabrica -------------------------------------------------------------
    @classmethod
    def create(cls, *, key: tuple, scope: str, instance: str, camera_id: str,
               camera: dict, source_kind: str, source_real: bool,
               source, provider, clock, profile: dict, provider_info: dict,
               revision: str, transport=None, revision_marker: Optional[dict] = None,
               session_id: Optional[str] = None, channel: Optional[str] = None,
               consumers_ttl_s: Optional[float] = None,
               startup_ttl_s: Optional[float] = None) -> "CameraRuntime":
        session_id = session_id or ("rts-" + uuid.uuid4().hex[:12])
        channel = channel or f"{scope}:{camera_id}:{session_id}"
        config = EngineConfig(
            scope=scope, session_id=session_id, profile=profile, workers=1,
            provider_key=(provider_info or {}).get("name", "provider"),
            channel=channel, revision=revision)
        engine = RealtimeEngine(source, provider, config=config, clock=clock,
                                transport=transport, revision_marker=revision_marker)
        return cls(
            key=key, session_id=session_id, channel=channel, engine=engine,
            source=source, provider=provider, clock=clock,
            scope=scope, instance=instance, camera_id=camera_id, camera=camera,
            source_kind=source_kind, source_real=source_real, profile=profile,
            provider_info=provider_info, revision=revision, transport=transport,
            consumers_ttl_s=consumers_ttl_s, startup_ttl_s=startup_ttl_s)

    # -- ciclo de vida -------------------------------------------------------
    def start(self) -> "CameraRuntime":
        with self._lock:
            if self.closed or self.closing:
                raise RuntimeError("CameraRuntime cerrado")
            if self._started:
                return self
            self.engine.start()
            self._started = True
        return self

    def is_active(self) -> bool:
        """True si el runtime admite nuevas leases (ni cerrado ni en cierre)."""
        with self._lock:
            return not self.closed and not self.closing

    def begin_closing(self) -> bool:
        """Transicion atomica running -> closing.

        Devuelve True solo al primer llamador; un runtime en cierre o cerrado no
        puede volver a admitir leases ni ser devuelto por el pool. La decision de
        retirar un runtime sin leases y esta transicion se toman bajo el mismo
        lock en ``LeaseManager``.
        """
        with self._lock:
            if self.closed or self.closing:
                return False
            self.closing = True
            return True

    def close(self) -> None:
        with self._lock:
            if self._close_started:
                return
            self.closing = True
            self.closed = True
            self._close_started = True
        try:
            self.engine.close()
        except Exception:  # noqa: BLE001
            pass

    # Alias explicito para quien llama desde un pool/servicio.
    stop = close

    # -- consumidores y recolecta -------------------------------------------
    def update_subscribers(self, n: int, now_s: Optional[float] = None) -> None:
        """Actualiza el numero de suscriptores WS observado en el transporte."""
        now = time.time() if now_s is None else float(now_s)
        with self._lock:
            if int(n) > 0:
                self._had_subscribers = True
                self._last_subscriber_s = now

    def mark_subscriber(self, now_s: Optional[float] = None) -> None:
        self.update_subscribers(1, now_s)

    def should_reap(self, now_s: Optional[float] = None) -> bool:
        """True si el runtime debe cerrarse por no tener consumidores."""
        now = time.time() if now_s is None else float(now_s)
        with self._lock:
            if self.closed:
                return False
            if self._had_subscribers:
                if not self.consumers_ttl_s:
                    return False
                ref = self._last_subscriber_s if self._last_subscriber_s is not None \
                    else self.started_at_s
                return (now - ref) >= float(self.consumers_ttl_s)
            if self.startup_ttl_s:
                # Nunca llego a conectar un consumidor (p. ej. POST sin WS).
                return (now - self.started_at_s) >= float(self.startup_ttl_s)
            return False

    def age_s(self, now_s: Optional[float] = None) -> float:
        now = time.time() if now_s is None else float(now_s)
        return max(0.0, now - self.started_at_s)

    def info(self) -> dict:
        return {
            "runtime_key": list(self.key),
            "session_id": self.session_id,
            "channel": self.channel,
            "scope": self.scope,
            "instance": self.instance,
            "camera_id": self.camera_id,
            "source_kind": self.source_kind,
            "source_real": self.source_real,
            "provider": self.provider_info.get("name"),
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "closed": bool(self.closed),
            "closing": bool(self.closing),
        }


class _PendingAcquisition:
    __slots__ = ("event", "error")

    def __init__(self):
        self.event = threading.Event()
        self.error: Optional[BaseException] = None


class CameraRuntimePool:
    """Coleccion de ``CameraRuntime`` indexada por clave de camara y sesion."""

    def __init__(self, *, transport_getter: Optional[Callable[[], object]] = None,
                 consumers_ttl_s: Optional[float] = None,
                 startup_ttl_s: Optional[float] = None,
                 sweep_interval_s: float = 1.0,
                 on_reap: Optional[Callable[[CameraRuntime], None]] = None):
        self._lock = threading.RLock()
        self._by_key: dict[tuple, CameraRuntime] = {}
        self._by_session: dict[str, CameraRuntime] = {}
        # Single-flight por clave: garantiza exactamente un runtime bajo
        # peticiones concurrentes sin mantener el lock durante la creacion.
        self._acquisitions: dict[tuple, _PendingAcquisition] = {}
        self._transport_getter = transport_getter
        self.consumers_ttl_s = consumers_ttl_s
        self.startup_ttl_s = startup_ttl_s
        self.sweep_interval_s = max(0.1, float(sweep_interval_s or 1.0))
        self.on_reap = on_reap
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def set_transport_getter(self, getter: Optional[Callable[[], object]]) -> None:
        self._transport_getter = getter

    # -- consulta/registro ---------------------------------------------------
    def get_by_key(self, key: tuple) -> Optional[CameraRuntime]:
        with self._lock:
            rt = self._by_key.get(tuple(key))
            if rt is not None and (rt.closed or rt.closing):
                return None
            return rt

    def get(self, session_id: str) -> Optional[CameraRuntime]:
        with self._lock:
            return self._by_session.get(str(session_id))

    def all(self) -> list[CameraRuntime]:
        with self._lock:
            return list(self._by_session.values())

    def register(self, runtime: CameraRuntime) -> CameraRuntime:
        with self._lock:
            self._by_key[runtime.key] = runtime
            self._by_session[runtime.session_id] = runtime
        return runtime

    def acquire_or_create(self, key: tuple,
                          factory: Callable[[], CameraRuntime]) -> CameraRuntime:
        """Adquiere el runtime existente o lo crea de forma atomica."""
        runtime, _created = self.acquire_or_create_with_info(key, factory)
        return runtime

    def acquire_or_create_with_info(
            self, key: tuple,
            factory: Callable[[], CameraRuntime]) -> tuple[CameraRuntime, bool]:
        """Como ``acquire_or_create`` pero devuelve ``(runtime, created)``.

        Un runtime en estado ``closing`` nunca se devuelve: se retira del pool
        de forma atomica al iniciar el cierre.
        """
        key = tuple(key)
        while True:
            with self._lock:
                rt = self._by_key.get(key)
                if rt is not None and not rt.closed and not rt.closing:
                    return rt, False
                pending = self._acquisitions.get(key)
                if pending is None:
                    pending = _PendingAcquisition()
                    self._acquisitions[key] = pending
                    creator = True
                else:
                    creator = False
            if creator:
                runtime: Optional[CameraRuntime] = None
                try:
                    runtime = factory()
                    runtime.start()
                except BaseException as exc:  # noqa: BLE001
                    with self._lock:
                        if self._acquisitions.get(key) is pending:
                            self._acquisitions.pop(key, None)
                        pending.error = exc
                        pending.event.set()
                    if runtime is not None:
                        try:
                            runtime.close()
                        except Exception:  # noqa: BLE001
                            pass
                    raise
                stale: Optional[CameraRuntime] = None
                with self._lock:
                    existing = self._by_key.get(key)
                    if existing is not None and not existing.closed \
                            and not existing.closing and existing is not runtime:
                        self._acquisitions.pop(key, None)
                        pending.event.set()
                        stale = runtime
                    else:
                        self._by_key[key] = runtime
                        self._by_session[runtime.session_id] = runtime
                        self._acquisitions.pop(key, None)
                        pending.event.set()
                if stale is not None:
                    try:
                        stale.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return existing, False
                return runtime, True
            # Espera concurrente: no mantiene el lock mientras espera.
            pending.event.wait()
            if pending.error is not None:
                # El creador fallo: este peticionario lo reintenta (y si vuelve
                # a fallar, propagara su propio error sin dejar estado parcial).
                continue

    def remove(self, session_id: str) -> Optional[CameraRuntime]:
        sid = str(session_id)
        with self._lock:
            rt = self._by_session.pop(sid, None)
            if rt is not None and self._by_key.get(rt.key) is rt:
                self._by_key.pop(rt.key, None)
            return rt

    def remove_runtime(self, runtime: CameraRuntime) -> None:
        with self._lock:
            if self._by_key.get(runtime.key) is runtime:
                self._by_key.pop(runtime.key, None)
            if self._by_session.get(runtime.session_id) is runtime:
                self._by_session.pop(runtime.session_id, None)

    # -- recolecta de sesiones huerfanas ------------------------------------
    def start_reaper(self) -> None:
        if not (self.consumers_ttl_s or self.startup_ttl_s):
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._reaper_loop,
                                            name="jv-runtime-reaper", daemon=True)
            self._thread.start()

    def _reaper_loop(self) -> None:
        while not self._stop.wait(self.sweep_interval_s):
            try:
                self.sweep()
            except Exception:  # noqa: BLE001
                pass

    def sweep(self, now_s: Optional[float] = None) -> list[CameraRuntime]:
        now = time.time() if now_s is None else float(now_s)
        transport = None
        if self._transport_getter is not None:
            try:
                transport = self._transport_getter()
            except Exception:  # noqa: BLE001
                transport = None
        with self._lock:
            runtimes = list(self._by_session.values())
        reaped: list[CameraRuntime] = []
        to_close: list[CameraRuntime] = []
        for rt in runtimes:
            if transport is not None and not rt.closed:
                try:
                    stats = transport.channel_stats(rt.channel)
                    subs = len(stats.get("subscribers") or [])
                except Exception:  # noqa: BLE001
                    subs = 0
                rt.update_subscribers(subs, now)
        for rt in runtimes:
            with self._lock:
                if rt.closed or rt.closing:
                    continue
                if not rt.should_reap(now):
                    continue
                # Retirada atomica: marcar cierre y sacar del pool antes de cerrar
                # (sin mantener el lock durante runtime.close()).
                if not rt.begin_closing():
                    continue
                if self._by_key.get(rt.key) is rt:
                    self._by_key.pop(rt.key, None)
                if self._by_session.get(rt.session_id) is rt:
                    self._by_session.pop(rt.session_id, None)
                reaped.append(rt)
                to_close.append(rt)
        for rt in to_close:
            rt.close()
            if self.on_reap is not None:
                try:
                    self.on_reap(rt)
                except Exception:  # noqa: BLE001
                    pass
        return reaped

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None
        for rt in self.all():
            rt.close()
        with self._lock:
            self._by_key.clear()
            self._by_session.clear()


__all__ = [
    "CameraRuntime", "CameraRuntimePool", "make_runtime_key", "canonical_provider_name",
]
