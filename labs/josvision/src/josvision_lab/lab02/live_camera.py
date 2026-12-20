"""LAB02.1 · Entrada en directo con tiempos honestos (laboratorio, sin importar el motor).

Reglas:
* Sella ``t_recv_us`` (reloj monótono, dominio ``mono:live``) y estima
  ``t_origin_us = t_recv_us - retraso_calibrado`` con ``t_err_us`` declarado.
* Captura de último fotograma con descarte contado (``LatestFrameCapture``, hilo propio;
  implementación propia, NO se importa ``motor.*``).
* Señal congelada: repetición de fotograma por hash => no se infiere de nuevo; se emite la
  pose anterior con ``status="degraded"`` y motivo ``frozen_frame`` (nunca se finge avance).
* Reconexión cambia de ``generation`` (reinicia ``seq``, no reutiliza el hash anterior).
* Cámara muda: el script/lector entrega eventos sin fotograma y la fuente emite ``Tick``
  para que la sesión pueda caducar por reloj.
* ``JOSVISION_FORBID_PROVIDER=1`` impide usar la fuente (misma guarda que LAB01).
* La cámara real (``OpenCVCamera``) importa ``cv2`` de forma perezosa; no se ha probado
  con hardware todavía.
"""
from __future__ import annotations

import hashlib
import math
import os
import statistics
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from josvision import Observation, Tick

from ..providers.pose_onnx import ProviderForbiddenError

CLOCK_DOMAIN_LIVE = "mono:live"


def payload_hash(payload) -> str:
    """Hash estable del contenido del fotograma (bytes o ndarray con ``tobytes``)."""
    if payload is None:
        return ""
    if isinstance(payload, (bytes, bytearray, memoryview)):
        data = bytes(payload)
    elif hasattr(payload, "tobytes"):
        data = payload.tobytes()
    else:
        data = repr(payload).encode("utf-8", "replace")
    return hashlib.sha1(data).hexdigest()


@dataclass(frozen=True)
class CameraEvent:
    """Evento de cámara: fotograma nuevo o silencio (``payload is None``).

    ``connection`` identifica la conexión física; un cambio equivale a reconexión.
    """
    t_us: int
    payload: object = None
    size: tuple = (1280, 720)
    connection: int = 0


class ScriptedCamera:
    """Doble de prueba sin hardware: repite una lista de ``CameraEvent`` (reloj virtual)."""

    def __init__(self, events: Iterable[CameraEvent]):
        self._events = list(events)
        self.closed = False

    def __iter__(self):
        return iter(self._events)

    def close(self) -> None:
        self.closed = True


class OpenCVCamera:
    """Cámara real USB/RTSP con OpenCV (importación perezosa). Uso físico pendiente.

    Entrega un ``CameraEvent`` por lectura con ``t_us`` monótono en microsegundos. Si una
    lectura falla, incrementa ``generation`` (reconexión) y reintenta tras una pausa.
    """

    def __init__(self, device=0, reconnect_delay_s: float = 0.5):
        self.device = device
        self.reconnect_delay_s = float(reconnect_delay_s)
        self.generation = 0
        self.closed = False

    def __iter__(self):
        import cv2  # perezoso

        cap = cv2.VideoCapture(self.device)
        try:
            while not self.closed:
                ok, frame = cap.read()
                if not ok:
                    self.generation += 1
                    cap.release()
                    time.sleep(self.reconnect_delay_s)
                    cap = cv2.VideoCapture(self.device)
                    continue
                t_us = time.monotonic_ns() // 1000
                h, w = frame.shape[:2]
                yield CameraEvent(t_us=t_us, payload=frame, size=(w, h), connection=self.generation)
        finally:
            cap.release()

    def close(self) -> None:
        self.closed = True


class LatestFrameCapture:
    """Último fotograma con descarte contado en un hilo propio (no bloquea a los consumidores).

    Implementación propia (sin importar ``motor``): si llega un fotograma nuevo antes de que
    se recoja el anterior, el anterior se descarta y se cuenta en ``dropped``.
    """

    def __init__(self, read_frame: Callable[[], Optional[CameraEvent]],
                 min_interval_s: float = 0.0):
        self._read_frame = read_frame
        self._min_interval_s = float(min_interval_s)
        self._lock = threading.Lock()
        self._latest: Optional[CameraEvent] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.frames_read = 0
        self.frames_dropped = 0
        self.read_errors = 0
        self.generation = 0

    def push(self, event: CameraEvent) -> None:
        with self._lock:
            self.frames_read += 1
            if self._latest is not None:
                self.frames_dropped += 1          # se reemplaza el más antiguo (último fotograma)
            self._latest = event
            self.generation = event.connection

    def take(self) -> Optional[CameraEvent]:
        with self._lock:
            ev, self._latest = self._latest, None
            return ev

    def counters(self) -> dict:
        with self._lock:
            return {"frames_read": self.frames_read, "frames_dropped": self.frames_dropped,
                    "read_errors": self.read_errors, "generation": self.generation,
                    "has_latest": self._latest is not None}

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ev = self._read_frame()
            except Exception:  # noqa: BLE001 - la cámara no debe tumbar el proceso
                with self._lock:
                    self.read_errors += 1
                    self.generation += 1
                self._stop.wait(max(self._min_interval_s, 0.05))
                continue
            if ev is not None:
                self.push(ev)
            if self._min_interval_s:
                self._stop.wait(self._min_interval_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="jv-live-capture", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None


def _p95(sorted_values: list) -> float:
    n = len(sorted_values)
    if not n:
        return 0.0
    rank = max(1, math.ceil(0.95 * n))
    return float(sorted_values[rank - 1])


def estimate_capture_delay(pairs: Iterable) -> dict:
    """Estima el retraso de captura a partir de destellos con instante conocido.

    ``pairs``: iterable de ``(t_evento_fisico_us, t_fotograma_recibido_us)``.
    Devuelve mediana, p95 y dispersión (sigma) como ``t_err_us`` declarable.
    """
    delays = sorted(int(b) - int(a) for a, b in pairs)
    if not delays:
        return {"n": 0, "median_us": None, "p95_us": None, "sigma_us": None,
                "max_us": None, "mean_us": None}
    sigma = statistics.pstdev(delays) if len(delays) > 1 else 0.0
    return {
        "n": len(delays),
        "median_us": int(round(statistics.median(delays))),
        "p95_us": int(round(_p95(delays))),
        "sigma_us": int(round(sigma)),
        "max_us": int(delays[-1]),
        "mean_us": int(round(statistics.fmean(delays))),
    }


class LiveCameraSource:
    """Fuente JosVision en directo: ``Observation(origin="live")`` + ``Tick`` por silencio."""

    def __init__(self, camera, pose_fn: Callable[[object, tuple], object], *,
                 source_id: str = "live-cam-0", session_id: str = "lab02",
                 clock_domain: str = CLOCK_DOMAIN_LIVE, delay_us: int = 0,
                 delay_err_us: int = 0, track_id: str = "t0",
                 provider_name: str = "injected-pose", provider_version: str = "1"):
        if os.environ.get("JOSVISION_FORBID_PROVIDER"):
            raise ProviderForbiddenError("proveedor de pose prohibido por JOSVISION_FORBID_PROVIDER")
        self.camera = camera
        self.pose_fn = pose_fn
        self.source_id = source_id
        self.session_id = session_id
        self.clock_domain = clock_domain
        self.delay_us = int(delay_us)
        self.delay_err_us = int(delay_err_us)
        self.track_id = track_id
        self.provider_name = provider_name
        self.provider_version = provider_version
        self.generation = 0
        self.frames_read = 0
        self.frames_emitted = 0
        self.frozen_frames = 0
        self.silent_ticks = 0
        self.reconnections = 0
        self.inference_calls = 0
        self.closed = False
        self._first_t_recv_us = None
        self._last_t_recv_us = None

    def info(self) -> dict:
        return {
            "source_id": self.source_id, "origin": "live", "provider": self.provider_name,
            "provider_version": self.provider_version, "clock": self.clock_domain,
            "delay_us": self.delay_us, "delay_err_us": self.delay_err_us,
            "camera_class": type(self.camera).__name__,
        }

    def _joints_data(self, result, status: str) -> dict:
        if status == "no_subject":
            return {"joints": {}}
        joints = getattr(result, "joints", None) or {}
        return {"joints": {
            name: {"x": j.x, "y": j.y, "visible": bool(j.visible), "q": float(j.q)}
            for name, j in joints.items()
        }}

    def __iter__(self):
        seq = 0
        last_conn = None
        last_hash = None
        last_result = None
        try:
            for ev in self.camera:
                if self.closed:
                    break
                if ev.payload is None:
                    self.silent_ticks += 1
                    yield Tick(int(ev.t_us))
                    continue
                self.frames_read += 1
                t_recv = int(ev.t_us)
                if last_conn is None:
                    last_conn = ev.connection
                    self.generation = ev.connection
                elif ev.connection != last_conn:
                    last_conn = ev.connection
                    self.reconnections += 1
                    self.generation = ev.connection
                    seq = 0
                    last_hash, last_result = None, None
                t_origin = max(0, t_recv - self.delay_us)
                h = payload_hash(ev.payload)
                if h == last_hash and last_result is not None:
                    self.frozen_frames += 1
                    result = last_result
                    status = "degraded"
                    reason = "frozen_frame"
                    frozen = True
                else:
                    result = self.pose_fn(ev.payload, tuple(ev.size))
                    self.inference_calls += 1
                    status, reason = result.status, result.reason
                    last_hash, last_result = h, result
                    frozen = False
                size = tuple(ev.size)
                obs = Observation(
                    obs_id=f"{self.source_id}:g{self.generation}:{seq}", seq=seq,
                    session_id=self.session_id, source_id=self.source_id,
                    generation=self.generation, track_id=self.track_id, kind="body.pose2d",
                    origin="live", nature="observed", t_origin_us=t_origin,
                    clock=self.clock_domain, t_err_us=max(0, self.delay_err_us),
                    frame="image_norm", frame_size=size,
                    data=self._joints_data(result, status), status=status,
                    quality=(None if status == "no_subject" else float(getattr(result, "quality", 0.0))),
                    t_recv_us=t_recv, recv_clock=self.clock_domain,
                    provenance={
                        "provider": self.provider_name,
                        "provider_version": self.provider_version,
                        "scene_reason": reason, "frozen": frozen,
                        "content_hash": h, "calibrated_delay_us": self.delay_us,
                        "calibrated_err_us": self.delay_err_us,
                        "camera_generation": self.generation,
                    },
                )
                seq += 1
                self.frames_emitted += 1
                if self._first_t_recv_us is None:
                    self._first_t_recv_us = t_recv
                self._last_t_recv_us = t_recv
                yield obs
        finally:
            self.close()

    def close(self) -> None:
        self.closed = True
        closer = getattr(self.camera, "close", None)
        if callable(closer):
            closer()
