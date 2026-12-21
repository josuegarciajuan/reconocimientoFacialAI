"""Adaptadores universales de entrada de JosVision Runtime.

Interfaz comun ``VideoSource``: abrir, iniciar, lectura asincrona, ultimo
fotograma, metadatos, estado, diagnostico, reconexion, parada y liberacion.

Adaptadores implementados:

* ``synthetic``  - fuente determinista (patron codificado; opcionalmente JPEG real).
* ``mjpeg_http`` - MJPEG HTTP persistente (bridge camaraip / rf-live). Sin reencode.
* ``snapshot``   - JPEG por sondeos (compatibilidad degradada; se clasifica como tal).
* ``file_video`` - video grabado decodificado con PyAV (H.264/H.265 reales, PTS).
* ``rtsp_ffmpeg``- RTSP via proceso ffmpeg (MJPEG a stdout) y decodificacion de archivo.
* ``usb``        - webcam USB/UVC via OpenCV (extra opcional; requiere dispositivo).

Ningun adaptador registra ni devuelve URL con credenciales: los errores se
sanean con ``sanitize_url``/``sanitize_error``.

La captura es independiente del consumidor: el hilo lector mantiene SIEMPRE el
ultimo fotograma en una ranura unica y nunca encola indefinidamente. La
reconexion incrementa la GENERACION y reinicia la secuencia.
"""
from __future__ import annotations

import abc
import base64
import hashlib
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

from .buffers import LatestSlot, StoredFrame
from .timing import FrameIdentity, US_PER_S

MAX_FRAME_BYTES = 8 * 1024 * 1024
_EPS = 1e-9


class SourceError(RuntimeError):
    """Fallo controlado de una fuente con codigo estable y mensaje saneado."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {sanitize_error(message)}")
        self.code = code
        self.message = sanitize_error(message)


class SourceUnavailable(SourceError):
    """La fuente no puede abrirse: dependencia opcional o dispositivo ausente."""


# --------------------------------------------------------------------------
# Saneado de errores y URLs (nunca credenciales ni query con token)
# --------------------------------------------------------------------------

_CRED_RE = None


def sanitize_url(url: Optional[str]) -> str:
    """Devuelve solo esquema, host y ruta. Elimina usuario, clave y query."""
    if not url:
        return ""
    try:
        u = urlsplit(str(url))
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
        path = u.path or ""
        if u.scheme:
            return f"{u.scheme}://{host}{port}{path}"
        return path
    except Exception:  # noqa: BLE001
        return "<url>"


def sanitize_error(message: str) -> str:
    """Elimina URLs, tokens y cadenas que parezcan secreto de un mensaje de error."""
    import re
    text = str(message)
    text = re.sub(r"(?:rtsp|rtsps|https?)://[^\s,;)\]]+",
                  lambda m: sanitize_url(m.group(0)), text)
    lowered = text.lower()
    markers = ("password", "passwd", "token", "secret", "api_key", "apikey", "bearer")
    if any(marker in lowered for marker in markers):
        parts = []
        for word in text.split():
            if any(marker in word.lower() for marker in markers):
                parts.append("<redacted>")
            else:
                parts.append(word)
        text = " ".join(parts)
    return text


# --------------------------------------------------------------------------
# Reloj local del proceso
# --------------------------------------------------------------------------

class LocalClock:
    """Reloj monotono del proceso en microsegundos, con dominio declarado.

    ``offset_us`` adelanta el origen (util para pruebas con retrasos grandes sin
    que los timestamps de origen queden por debajo de cero).
    """

    def __init__(self, domain: Optional[str] = None, machine: Optional[str] = None,
                 offset_us: int = 0):
        self._t0_ns = time.monotonic_ns() - int(offset_us) * 1000
        host = machine or socket.gethostname() or "host"
        self.domain = domain or f"mono:{host}"
        self.machine = host
        self.monotonic = True

    def now_us(self) -> int:
        return (time.monotonic_ns() - self._t0_ns) // 1000


# --------------------------------------------------------------------------
# Metadatos y estado
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceInfo:
    kind: str
    protocol: str
    description: str
    timing_support: str            # origin | pts | unknown
    declared_fps: Optional[float]
    width: Optional[int]
    height: Optional[int]
    available: bool = True
    unavailable_reason: str = ""
    optional_dependency: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind, "protocol": self.protocol, "description": self.description,
            "timing_support": self.timing_support, "declared_fps": self.declared_fps,
            "width": self.width, "height": self.height, "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "optional_dependency": self.optional_dependency,
        }


@dataclass
class RawFrame:
    """Fotograma tal como lo entrega un adaptador (antes de asignar identidad)."""
    payload: bytes
    width: int
    height: int
    fmt: str
    t_origin_us: Optional[int] = None
    origin_clock: Optional[str] = None
    t_err_us: Optional[int] = None
    seq: Optional[int] = None            # secuencia declarada por la fuente (opcional)
    same_payload: bool = False
    decoded: bool = True


# --------------------------------------------------------------------------
# Interfaz comun
# --------------------------------------------------------------------------

class VideoSource(abc.ABC):
    """Base de todos los adaptadores. Un hilo lector mantiene el ultimo fotograma."""

    kind = "base"
    protocol = "abstract"
    timing_support = "unknown"

    def __init__(self, *, scope: str, camera_id: str, session_id: str = "s1",
                 declared_fps: Optional[float] = None, clock: Optional[LocalClock] = None,
                 reconnect_backoff_s: tuple = (0.2, 0.5, 1.0, 2.0, 5.0),
                 stall_after_s: float = 2.0, fps_window_s: float = 2.0,
                 frame_sink: Optional[Callable[[FrameIdentity, RawFrame], None]] = None):
        if not scope or not camera_id:
            raise ValueError("VideoSource: scope y camera_id son obligatorios")
        self.scope = str(scope)
        self.camera_id = str(camera_id)
        self.session_id = str(session_id)
        self.declared_fps = declared_fps
        self.clock = clock or LocalClock()
        self.reconnect_backoff_s = tuple(reconnect_backoff_s)
        self.stall_after_s = float(stall_after_s)
        self.fps_window_s = float(fps_window_s)
        self.frame_sink = frame_sink

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._slot = LatestSlot()
        self._generation = 0
        self._seq = 0
        self._last_seq_in_gen: Optional[int] = None
        self._state = "connecting"
        self._connected_once = False
        self._reconnects = 0
        self._frames_received = 0
        self._frames_unique = 0
        self._frames_out_of_order = 0
        self._frames_duplicated = 0
        self._frames_same_payload = 0
        self._frames_failed = 0
        self._decode_ok = 0
        self._decode_failed = 0
        self._recv_times: deque = deque()
        self._last_recv_us: Optional[int] = None
        self._last_error: str = ""
        self._last_error_code: str = ""
        self._last_payload_hash: Optional[str] = None
        self._payload_identical_count = 0
        self._started_at_us: Optional[int] = None
        self._info: Optional[SourceInfo] = None
        self._opened = False

    # -- ciclo de vida -------------------------------------------------------
    def open(self) -> SourceInfo:
        """Valida y prepara la fuente (no abre la conexion de red todavia)."""
        self._info = self._prepare()
        self._opened = True
        return self._info

    def start(self) -> None:
        if not self._opened:
            self.open()
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._started_at_us = self.clock.now_us()
        self._thread = threading.Thread(target=self._run, name=f"jv-src-{self.scope}-{self.camera_id}",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake_reader()
        try:
            self._interrupt_blocking()
        except Exception:  # noqa: BLE001
            pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=5.0)
        self._thread = None
        try:
            self._close_resources()
        except Exception:  # noqa: BLE001
            pass
        self._state = "stopped"
        self._slot.clear()

    def close(self) -> None:
        self.stop()

    # -- lectura -------------------------------------------------------------
    def latest(self) -> Optional[StoredFrame]:
        return self._slot.get()

    def wait_newer(self, after_seq: Optional[int], *, timeout_s: float = 0.2,
                   generation: Optional[int] = None) -> Optional[StoredFrame]:
        return self._slot.wait_newer(after_seq, timeout_s=timeout_s, generation=generation)

    def info(self) -> SourceInfo:
        if self._info is None:
            self._info = self._prepare()
        return self._info

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def status(self) -> dict:
        with self._lock:
            now = self.clock.now_us()
            age = (now - self._last_recv_us) if self._last_recv_us is not None else None
            fps = self._measured_fps_locked(now)
            state = self._state
            stalled = bool(age is not None and age > int(self.stall_after_s * US_PER_S)
                           and state == "streaming")
            if stalled:
                state = "stalled"
            return {
                "kind": self.kind, "protocol": self.protocol,
                "state": state, "stalled": stalled,
                "generation": self._generation, "seq": self._last_seq_in_gen,
                "frames_received": self._frames_received,
                "frames_unique": self._frames_unique,
                "frames_duplicated": self._frames_duplicated,
                "frames_out_of_order": self._frames_out_of_order,
                "frames_same_payload": self._frames_same_payload,
                "payload_identical": self._payload_identical_count,
                "frames_failed": self._frames_failed,
                "frames_decoded": self._decode_ok,
                "frames_decode_failed": self._decode_failed,
                "declared_fps": self.declared_fps,
                "measured_fps": fps,
                "last_frame_age_us": age,
                "last_error": self._last_error,
                "last_error_code": self._last_error_code,
                "reconnects": self._reconnects,
                "timing_known": self.timing_support != "unknown",
                "uptime_us": (now - self._started_at_us) if self._started_at_us is not None else None,
            }

    def diagnostics(self) -> dict:
        st = self.status()
        return {
            "source": st,
            "info": self.info().as_dict(),
            "latest_seq": self._slot.stats()["seq"],
        }

    def _measured_fps_locked(self, now_us: int) -> Optional[float]:
        cutoff = now_us - int(self.fps_window_s * US_PER_S)
        while self._recv_times and self._recv_times[0] < cutoff:
            self._recv_times.popleft()
        n = len(self._recv_times)
        if n < 2:
            return None
        span = self._recv_times[-1] - self._recv_times[0]
        if span <= 0:
            return None
        return round((n - 1) / (span / US_PER_S), 3)

    def approximate_expected_fps(self) -> Optional[float]:
        """FPS que la fuente puede razonablemente entregar (declarado o medido)."""
        if self.declared_fps:
            return float(self.declared_fps)
        return self.status().get("measured_fps")

    # -- hilo lector ---------------------------------------------------------
    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                self._open_connection()
                with self._lock:
                    self._generation += 1
                    self._seq = 0
                    self._last_seq_in_gen = None
                    self._state = "streaming"
                    self._connected_once = True
                attempt = 0
                self._read_loop()
                if self._stop.is_set():
                    break
                if self._exhausted():
                    with self._lock:
                        self._state = "stopped"
                    break
                raise SourceError("stream_ended", "la fuente termino de entregar fotogramas")
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                code = getattr(exc, "code", type(exc).__name__)
                with self._lock:
                    self._last_error_code = code
                    self._last_error = sanitize_error(getattr(exc, "message", str(exc)))
                    if self._connected_once:
                        self._reconnects += 1
                    self._state = "failed" if isinstance(exc, SourceUnavailable) else "disconnected"
                try:
                    self._close_resources()
                except Exception:  # noqa: BLE001
                    pass
                if isinstance(exc, SourceUnavailable):
                    break
                backoff = self.reconnect_backoff_s[min(attempt, len(self.reconnect_backoff_s) - 1)]
                attempt += 1
                if self._stop.wait(backoff):
                    break

    def _emit(self, raw: RawFrame) -> None:
        """Asigna secuencia/identidad, actualiza la ranura y los contadores."""
        with self._lock:
            if self._stop.is_set():
                return
            seq = raw.seq if raw.seq is not None else (self._seq + 1)
            if seq <= 0:
                seq = (self._last_seq_in_gen or 0) + 1
            last = self._last_seq_in_gen
            self._frames_received += 1
            if last is not None and seq == last:
                self._frames_duplicated += 1
                return
            if last is not None and seq < last:
                self._frames_out_of_order += 1
                return
            self._seq = seq
            self._last_seq_in_gen = seq
            self._frames_unique += 1
            now = self.clock.now_us()
            self._recv_times.append(now)
            self._last_recv_us = now
            if raw.decoded:
                self._decode_ok += 1
            else:
                self._decode_failed += 1
                self._frames_failed += 1
            if raw.same_payload:
                self._frames_same_payload += 1
            generation = self._generation
            identity = FrameIdentity(
                scope=self.scope, camera_id=self.camera_id, session_id=self.session_id,
                generation=generation, seq=seq,
                t_origin_us=raw.t_origin_us, origin_clock=raw.origin_clock,
                t_err_us=raw.t_err_us, t_recv_us=now, recv_clock=self.clock.domain,
                width=int(raw.width), height=int(raw.height), fmt=str(raw.fmt),
            )
        stored = StoredFrame(identity=identity, payload=raw.payload, nbytes=len(raw.payload or b""))
        self._slot.set(stored, now)
        if self.frame_sink is not None:
            try:
                self.frame_sink(identity, raw)
            except Exception:  # noqa: BLE001
                pass

    def _note_payload(self, payload: bytes) -> bool:
        """Devuelve True si el payload es identico al anterior (escena estatica o congelada)."""
        digest = hashlib.sha256(payload).digest()
        with self._lock:
            same = self._last_payload_hash == digest
            self._last_payload_hash = digest
            if same:
                self._payload_identical_count += 1
            return same

    def _exhausted(self) -> bool:
        """True si la fuente finita ha terminado con normalidad (no es un fallo)."""
        return False

    def _wake_reader(self) -> None:
        cond = getattr(self, "_cond", None)
        if cond is not None:
            try:
                cond.acquire()
                cond.notify_all()
                cond.release()
            except Exception:  # noqa: BLE001
                pass

    # -- hooks ---------------------------------------------------------------
    @abc.abstractmethod
    def _prepare(self) -> SourceInfo: ...

    @abc.abstractmethod
    def _open_connection(self) -> None: ...

    @abc.abstractmethod
    def _read_loop(self) -> None: ...

    def _close_resources(self) -> None:
        return None

    def _interrupt_blocking(self) -> None:
        return None


# --------------------------------------------------------------------------
# Utilidades de codec
# --------------------------------------------------------------------------

def jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Lee (ancho, alto) de las cabeceras SOF de un JPEG sin decodificarlo."""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        raise ValueError("no es un JPEG (falta SOI)")
    i = 2
    n = len(data)
    while i + 3 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xD9:
            break
        seg_len = (data[i + 2] << 8) | data[i + 3]
        if seg_len < 2:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD,
                      0xCE, 0xCF):
            if i + 8 < n:
                height = (data[i + 5] << 8) | data[i + 6]
                width = (data[i + 7] << 8) | data[i + 8]
                if width > 0 and height > 0:
                    return int(width), int(height)
            break
        i += 2 + seg_len
    raise ValueError("JPEG sin marcador SOF reconocible")


class JpegScanner:
    """Extrae fotogramas JPEG completos (SOI..EOI) de un flujo continuo."""

    def __init__(self, max_bytes: int = MAX_FRAME_BYTES):
        self.buf = bytearray()
        self.max_bytes = int(max_bytes)
        self.discarded_bytes = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        out: list[bytes] = []
        while True:
            start = self.buf.find(b"\xff\xd8")
            if start == -1:
                self.discarded_bytes += len(self.buf)
                self.buf.clear()
                break
            if start > 0:
                self.discarded_bytes += start
                del self.buf[:start]
            end = self.buf.find(b"\xff\xd9", 2)
            if end == -1:
                if len(self.buf) > self.max_bytes:
                    self.discarded_bytes += len(self.buf)
                    self.buf.clear()
                break
            frame = bytes(self.buf[: end + 2])
            del self.buf[: end + 2]
            out.append(frame)
        return out


# --------------------------------------------------------------------------
# Fuente sintetica determinista
# --------------------------------------------------------------------------

class SyntheticSource(VideoSource):
    """Fuente determinista. Patron visual decodificable o payload raw_rgb minimo.

    * ``fmt="jpeg"``: imagen JPEG real con barras de color y numero de fotograma
      dibujado (requiere Pillow). Evidencia: SYNTHETIC_VIDEO / REAL_CODEC(JPEG).
    * ``fmt="raw_rgb"``: bytes de ``width*height*3`` (sin codec; solo software).
    * ``origin="known"``: ``t_origin_us`` del reloj local al generar, con ``t_err_us``.
    * ``origin="unknown"``: sin timestamp de origen (declara incertidumbre).
    * ``static=True``: imagenes identicas legitimas (escena inmovil; no es congelacion).
    * ``stall_after``: deja de emitir fotogramas nuevos tras N (congelacion simulada).
    * ``fail_after``: fuerza un error de conexion tras N (prueba de reconexion).
    """

    kind = "synthetic"
    protocol = "synthetic"

    def __init__(self, *, scope: str, camera_id: str, session_id: str = "s1",
                 width: int = 320, height: int = 240, fps: float = 30.0,
                 frames: Optional[int] = None, fmt: str = "raw_rgb",
                 origin: str = "known", static: bool = False,
                 stall_after: Optional[int] = None, fail_after: Optional[int] = None,
                 t_err_us: int = 1000, origin_lag_us: int = 0, **kw):
        kw.pop("declared_fps", None)
        super().__init__(scope=scope, camera_id=camera_id, session_id=session_id,
                         declared_fps=float(fps), **kw)
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.max_frames = frames
        self.fmt = fmt if fmt in ("jpeg", "raw_rgb") else "raw_rgb"
        self.origin = origin
        self.static = bool(static)
        self.stall_after = stall_after
        self.fail_after = fail_after
        self.t_err_us = int(t_err_us)
        # Retraso conocido entre el origen del fotograma y su recepcion (buffer
        # artificial de la fuente): simula acumulacion previa al receptor.
        self.origin_lag_us = int(origin_lag_us)
        self._produced_in_conn = 0
        self._total_produced = 0
        self._static_payload: Optional[bytes] = None
        self._cond = threading.Condition()
        self.timing_support = "origin" if origin == "known" else "unknown"
        if self.fmt == "jpeg":
            try:
                import PIL  # noqa: F401
            except Exception:  # noqa: BLE001
                self.fmt = "raw_rgb"

    def _prepare(self) -> SourceInfo:
        return SourceInfo(
            kind=self.kind, protocol=self.protocol,
            description=f"sintetica {self.width}x{self.height}@{self.fps}FPS {self.fmt}",
            timing_support=self.timing_support, declared_fps=self.fps,
            width=self.width, height=self.height,
            optional_dependency="pillow" if self.fmt == "jpeg" else "",
        )

    def _exhausted(self) -> bool:
        return self.max_frames is not None and self._total_produced >= self.max_frames

    def _open_connection(self) -> None:
        self._produced_in_conn = 0

    def _close_resources(self) -> None:
        return None

    def _build_payload(self, seq: int) -> bytes:
        if self.static and self._static_payload is not None:
            return self._static_payload
        if self.fmt == "jpeg":
            payload = self._render_jpeg(seq)
        else:
            unit = bytes([(seq * 37 + 11) & 0xFF])
            payload = unit * (self.width * self.height * 3)
        if self.static:
            self._static_payload = payload
        return payload

    def _render_jpeg(self, seq: int) -> bytes:
        from io import BytesIO
        from PIL import Image, ImageDraw
        phase = (seq * 13) % max(1, self.width)
        img = Image.new("RGB", (self.width, self.height), (18, 24, 36))
        draw = ImageDraw.Draw(img)
        for i in range(8):
            on = (seq >> i) & 1
            x0 = 8 + i * max(4, self.width // 32)
            w = max(2, self.width // 40)
            draw.rectangle([x0, 8, x0 + w, 8 + (18 if on else 6)],
                           fill=(56, 189, 248) if on else (60, 70, 90))
        draw.rectangle([phase, self.height // 2 - 10, phase + 12, self.height // 2 + 10],
                       fill=(245, 158, 11))
        draw.text((8, self.height - 22), f"F{seq:06d}", fill=(231, 238, 247))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=70)
        return buf.getvalue()

    def _read_loop(self) -> None:
        interval = 1.0 / max(self.fps, 1e-3)
        t0 = time.monotonic()
        while not self._stop.is_set():
            if self.max_frames is not None and self._total_produced >= self.max_frames:
                return
            if self.fail_after is not None and self._produced_in_conn >= self.fail_after:
                raise SourceError("connection_lost", "fallo simulado de conexion")
            target = t0 + self._total_produced * interval
            delay = target - time.monotonic()
            if delay > 0 and self._stop.wait(delay):
                return
            if self.stall_after is not None and self._produced_in_conn >= self.stall_after:
                # sigue "conectada" pero no produce: la fuente queda congelada
                if self._stop.wait(0.05):
                    return
                continue
            seq = self._produced_in_conn + 1
            payload = self._build_payload(self._total_produced + 1)
            now = self.clock.now_us()
            if self.origin == "known":
                origin = max(0, now - self.origin_lag_us)
                err: Optional[int] = self.t_err_us
            else:
                origin = None
                err = None
            self._produced_in_conn += 1
            self._total_produced += 1
            self._emit(RawFrame(
                payload=payload, width=self.width, height=self.height, fmt=self.fmt,
                t_origin_us=origin, origin_clock=self.clock.domain if origin is not None else None,
                t_err_us=err, seq=seq, same_payload=self.static,
            ))


# --------------------------------------------------------------------------
# HTTP: MJPEG persistente y snapshot
# --------------------------------------------------------------------------

class _HttpBase(VideoSource):
    def __init__(self, *, url: str, timeout_s: float = 10.0, **kw):
        super().__init__(**kw)
        self.url = str(url)
        self.timeout_s = float(timeout_s)
        self._conn = None
        self._resp = None
        self._cond = threading.Condition()

    def _parse(self):
        u = urlsplit(self.url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise SourceError("bad_url", f"URL HTTP invalida: {sanitize_url(self.url)}")
        return u

    def _request(self, *, stream: bool):
        u = self._parse()
        scheme = u.scheme
        port = u.port or (443 if scheme == "https" else 80)
        host = u.hostname
        path = u.path or "/"
        if u.query:
            path = f"{path}?{u.query}"
        if scheme == "https":
            ctx = ssl.create_default_context()
            conn = _make_https_conn(host, port, timeout=self.timeout_s, context=ctx)
        else:
            import http.client
            conn = http.client.HTTPConnection(host, port, timeout=self.timeout_s)
        conn.request("GET", path, headers={
            "Accept": "multipart/x-mixed-replace, image/jpeg, */*",
            "Cache-Control": "no-store", "Pragma": "no-cache", "Connection": "close",
        })
        resp = conn.getresponse()
        return conn, resp

    def _interrupt_blocking(self) -> None:
        for obj in (self._resp, self._conn):
            try:
                if obj is not None:
                    obj.close()
            except Exception:  # noqa: BLE001
                pass

    def _close_resources(self) -> None:
        self._interrupt_blocking()
        self._conn = None
        self._resp = None


def _make_https_conn(host, port, *, timeout, context):
    import http.client
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)


class MjpegHttpSource(_HttpBase):
    """MJPEG HTTP persistente. Lee y decodifica cero veces: entrega el JPEG tal cual.

    Aptopara el bridge ``camaraip/stream`` y el MJPEG de rf-live: no ejecuta
    ffmpeg ni recodifica. La conexion es persistente y el receptor siempre
    conserva el ultimo fotograma completo.
    """

    kind = "mjpeg_http"
    protocol = "http-mjpeg"
    timing_support = "unknown"

    def __init__(self, *, url: str, **kw):
        super().__init__(url=url, **kw)
        self._scanner = JpegScanner()

    def _prepare(self) -> SourceInfo:
        self._parse()
        return SourceInfo(kind=self.kind, protocol=self.protocol,
                          description="MJPEG HTTP persistente",
                          timing_support=self.timing_support, declared_fps=None,
                          width=None, height=None)

    def _open_connection(self) -> None:
        self._scanner = JpegScanner()
        conn, resp = self._request(stream=True)
        if resp.status != 200:
            body = b""
            try:
                body = resp.read(256)
            except Exception:  # noqa: BLE001
                pass
            raise SourceError(f"http_{resp.status}", f"respuesta HTTP {resp.status} de la camara")
        self._conn = conn
        self._resp = resp

    def _read_loop(self) -> None:
        resp = self._resp
        if resp is None:
            raise SourceError("not_connected", "sin respuesta HTTP")
        while not self._stop.is_set():
            try:
                # ``read(n)`` en un flujo sin Content-Length puede bloquear hasta
                # llenar n bytes (varios fotogramas): read1 devuelve lo disponible.
                chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
            except (socket.timeout, TimeoutError) as exc:
                raise SourceError("read_timeout", f"timeout leyendo MJPEG: {exc}") from exc
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    return
                raise SourceError("read_error", str(exc)) from exc
            if not chunk:
                raise SourceError("stream_closed", "la camara cerro la conexion")
            for jpeg in self._scanner.feed(chunk):
                try:
                    w, h = jpeg_dimensions(jpeg)
                except ValueError:
                    self._decode_failed_locked()
                    continue
                same = self._note_payload(jpeg)
                self._emit(RawFrame(payload=jpeg, width=w, height=h, fmt="jpeg",
                                    t_origin_us=None, origin_clock=None, t_err_us=None,
                                    same_payload=same))

    def _decode_failed_locked(self) -> None:
        with self._lock:
            self._decode_failed += 1
            self._frames_failed += 1


class JpegSnapshotSource(_HttpBase):
    """Fuente JPEG por sondeos (compatibilidad degradada, nunca se presenta como video).

    Cada ``interval_s`` pide una imagen. Si el servidor responde 204/304 no hay
    imagen nueva (se cuenta ``polls_empty``). Si los bytes son identicos al
    anterior se marca ``same_payload``: puede ser una escena legitima inmovil,
    por lo que NO se declara congelacion solo por pixeles iguales.
    """

    kind = "snapshot"
    protocol = "http-snapshot"
    timing_support = "unknown"

    def __init__(self, *, url: str, interval_s: float = 0.2, **kw):
        kw.pop("declared_fps", None)
        super().__init__(url=url, **kw)
        self.interval_s = float(interval_s)
        self.declared_fps = 1.0 / max(self.interval_s, 1e-3)
        self._polls = 0
        self._polls_empty = 0
        self._last_etag = None
        self._last_modified = None
        self._last_len = None
        self._etag_unchanged = 0

    def _prepare(self) -> SourceInfo:
        self._parse()
        return SourceInfo(kind=self.kind, protocol=self.protocol,
                          description=f"JPEG snapshot cada {self.interval_s:.3f}s (no es video continuo)",
                          timing_support=self.timing_support,
                          declared_fps=self.declared_fps, width=None, height=None)

    def _open_connection(self) -> None:
        return None

    def _close_resources(self) -> None:
        try:
            if self._resp is not None:
                self._resp.close()
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn, self._resp = None, None

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            conn, resp = self._request(stream=True)
            self._conn, self._resp = conn, resp
            try:
                self._polls += 1
                if resp.status in (204, 304):
                    self._polls_empty += 1
                    continue
                if resp.status != 200:
                    resp.read(128)
                    raise SourceError(f"http_{resp.status}", f"snapshot HTTP {resp.status}")
                etag = resp.getheader("ETag")
                last_mod = resp.getheader("Last-Modified")
                data = resp.read(MAX_FRAME_BYTES + 1)
                if len(data) > MAX_FRAME_BYTES:
                    self._decode_failed_locked()
                    continue
                if (etag and etag == self._last_etag) or (
                        last_mod and last_mod == self._last_modified and
                        self._last_len == len(data)):
                    self._etag_unchanged += 1
                self._last_etag, self._last_modified, self._last_len = etag, last_mod, len(data)
                try:
                    w, h = jpeg_dimensions(data)
                except ValueError:
                    self._decode_failed_locked()
                    continue
                same = self._note_payload(data)
                self._emit(RawFrame(payload=data, width=w, height=h, fmt="jpeg",
                                    t_origin_us=None, t_err_us=None, same_payload=same))
            finally:
                try:
                    resp.close()
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn, self._resp = None, None
            elapsed = time.monotonic() - started
            wait = max(0.0, self.interval_s - elapsed)
            if wait and self._stop.wait(wait):
                return

    def _decode_failed_locked(self) -> None:
        with self._lock:
            self._decode_failed += 1
            self._frames_failed += 1

    def status(self) -> dict:
        out = super().status()
        out.update({"polls": self._polls, "polls_empty": self._polls_empty,
                    "etag_unchanged": self._etag_unchanged,
                    "source_class": "snapshot"})
        return out

    def diagnostics(self) -> dict:
        out = super().diagnostics()
        fps = out["source"].get("measured_fps")
        out["source"]["low_rate_snapshot"] = bool(fps is not None and fps < 5.0)
        return out


# --------------------------------------------------------------------------
# Video grabado (PyAV) y RTSP/ffmpeg
# --------------------------------------------------------------------------

class FileVideoSource(VideoSource):
    """Video grabado con PTS reales via PyAV (H.264/H.265/VP9...).

    ``origin_mode``: ``pts`` (reloj ``pts:<archivo>``, no comparable sin calibrar),
    ``local`` (instante local de entrega, error de una trama) o ``unknown``.
    """

    kind = "file_video"
    protocol = "file"

    def __init__(self, *, path: str, origin_mode: str = "pts", realtime: bool = True,
                 loop: bool = False, fps_override: Optional[float] = None, **kw):
        kw.pop("declared_fps", None)
        super().__init__(**kw)
        self.path = str(path)
        self.origin_mode = origin_mode if origin_mode in ("pts", "local", "unknown") else "pts"
        self.realtime = bool(realtime)
        self.loop = bool(loop)
        self.fps_override = fps_override
        self.timing_support = {"pts": "pts", "local": "origin", "unknown": "unknown"}[self.origin_mode]
        self._container = None
        self._stream = None
        self._pts_clock = f"pts:{os.path.basename(self.path)}"
        self._frame_interval_us = 33333
        self._first_pts_us = None

    def _prepare(self) -> SourceInfo:
        if not os.path.isfile(self.path):
            raise SourceUnavailable("file_missing", f"no existe el archivo de video {self.path}")
        try:
            import av  # noqa: F401
            import numpy  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable("dependency_missing",
                                    f"faltan extras de codec (av/numpy): {exc}") from exc
        return SourceInfo(kind=self.kind, protocol=self.protocol,
                          description=f"video grabado {os.path.basename(self.path)}",
                          timing_support=self.timing_support, declared_fps=self.fps_override,
                          width=None, height=None, optional_dependency="av,numpy")

    def _open_connection(self) -> None:
        import av
        self._container = av.open(self.path)
        if not self._container.streams.video:
            raise SourceError("no_video_stream", "el archivo no contiene video")
        self._stream = self._container.streams.video[0]
        self._stream.thread_type = "AUTO"
        fps = float(self._stream.average_rate) if self._stream.average_rate else None
        if self.fps_override:
            fps = self.fps_override
        if fps:
            self._frame_interval_us = int(round(US_PER_S / fps))
            if self.declared_fps is None:
                self.declared_fps = fps
        tb = float(self._stream.time_base) if self._stream.time_base else None
        self._time_base = tb
        self._first_pts_us = None

    def _exhausted(self) -> bool:
        return bool(getattr(self, "_finished_file", False)) and not self.loop

    def _close_resources(self) -> None:
        try:
            if self._container is not None:
                self._container.close()
        except Exception:  # noqa: BLE001
            pass
        self._container = None
        self._stream = None

    def _read_loop(self) -> None:
        import numpy as np
        container = self._container
        stream = self._stream
        if container is None or stream is None:
            raise SourceError("not_connected", "contenedor no abierto")
        base_mono = time.monotonic()
        frame_index = 0
        emitted = 0
        gen = container.decode(stream)
        while not self._stop.is_set():
            try:
                frame = next(gen)
            except StopIteration:
                if self.loop:
                    container.seek(0, any_frame=False, backward=True, stream=stream)
                    gen = container.decode(stream)
                    continue
                self._finished_file = True
                return
            except Exception as exc:  # noqa: BLE001
                # PyAV senala el final de archivo con EOFError (no StopIteration).
                if type(exc).__name__ in ("EOFError", "InvalidDataError") and \
                        getattr(exc, "errno", None) in (None, 541478725, -541478725):
                    if self.loop:
                        container.seek(0, any_frame=False, backward=True, stream=stream)
                        gen = container.decode(stream)
                        continue
                    self._finished_file = True
                    return
                raise SourceError("decode_failed", f"decodificacion fallida: {exc}") from exc
            img = frame.to_ndarray(format="rgb24")
            h, w = img.shape[0], img.shape[1]
            payload = img.tobytes()
            pts_us = None
            if frame.pts is not None and self._time_base:
                pts_us = int(round(frame.pts * self._time_base * US_PER_S))
                if self._first_pts_us is None:
                    self._first_pts_us = pts_us
                if self.realtime:
                    target = base_mono + max(0.0, (pts_us - self._first_pts_us) / US_PER_S)
                    delay = target - time.monotonic()
                    if delay > 0 and self._stop.wait(delay):
                        return
            if self.origin_mode == "pts" and pts_us is not None:
                origin, clock, err = pts_us, self._pts_clock, self._frame_interval_us
            elif self.origin_mode == "local":
                origin, clock, err = self.clock.now_us(), self.clock.domain, self._frame_interval_us
            else:
                origin, clock, err = None, None, None
            frame_index += 1
            emitted += 1
            same = self._note_payload(payload)
            self._emit(RawFrame(payload=payload, width=w, height=h, fmt="raw_rgb",
                                t_origin_us=origin, origin_clock=clock, t_err_us=err,
                                same_payload=same))


def build_ffmpeg_args(url_or_path: str, *, transport: str = "tcp",
                      fps: Optional[float] = None, scale: Optional[str] = None,
                      quality: int = 5, realtime_file: bool = True,
                      low_latency: bool = True) -> list[str]:
    """Argumentos ffmpeg para RTSP o archivo -> MJPEG por stdout.

    Es una funcion pura (probada sin lanzar ffmpeg). No usa ``fps=`` para
    'fabricar' frecuencia: solo se anade si el usuario lo pide explicitamente.
    """
    args: list[str] = []
    is_rtsp = str(url_or_path).lower().startswith("rtsp://")
    if is_rtsp:
        args += ["-rtsp_transport", transport]
        if low_latency:
            args += ["-fflags", "nobuffer", "-flags", "low_delay", "-analyzeduration", "1000000"]
    if not is_rtsp and realtime_file:
        args += ["-re"]
    args += ["-loglevel", "error", "-i", str(url_or_path)]
    filters = []
    if fps:
        filters.append(f"fps={fps}")
    if scale:
        filters.append(f"scale={scale}")
    if filters:
        args += ["-vf", ",".join(filters)]
    args += ["-q:v", str(int(quality)), "-f", "mjpeg", "-"]
    return args


class RtspFfmpegSource(VideoSource):
    """RTSP (o archivo) decodificado por ffmpeg -> MJPEG por stdout.

    Se usa el mismo camino de decodificacion para RTSP y para un H.264 local
    (prueba reproducible sin servidor RTSP). Los errores nunca incluyen la URL.
    """

    kind = "rtsp_ffmpeg"
    protocol = "rtsp"
    timing_support = "unknown"

    def __init__(self, *, url: str, ffmpeg_bin: str = "ffmpeg", transport: str = "tcp",
                 fps: Optional[float] = None, scale: Optional[str] = None,
                 quality: int = 5, realtime_file: bool = True, **kw):
        kw.pop("declared_fps", None)
        super().__init__(**kw)
        self.url = str(url)
        self.ffmpeg_bin = ffmpeg_bin
        self.transport = transport
        self.out_fps = fps
        self.scale = scale
        self.quality = quality
        self.realtime_file = realtime_file
        self.declared_fps = fps
        self._proc: Optional[subprocess.Popen] = None
        self._scanner = JpegScanner()
        self._is_file = not self.url.lower().startswith(("rtsp://", "rtsps://"))

    def _prepare(self) -> SourceInfo:
        if self._is_file and not os.path.isfile(self.url):
            raise SourceUnavailable("file_missing", "no existe el archivo fuente")
        return SourceInfo(
            kind=self.kind, protocol="file-ffmpeg" if self._is_file else "rtsp",
            description="ffmpeg -> MJPEG (transporte " + self.transport + ")",
            timing_support=self.timing_support, declared_fps=self.out_fps,
            width=None, height=None,
        )

    def _open_connection(self) -> None:
        args = build_ffmpeg_args(self.url, transport=self.transport, fps=self.out_fps,
                                 scale=self.scale, quality=self.quality,
                                 realtime_file=self.realtime_file)
        try:
            self._proc = subprocess.Popen([self.ffmpeg_bin, *args], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except FileNotFoundError as exc:
            raise SourceUnavailable("ffmpeg_missing", "binario ffmpeg no disponible") from exc
        self._scanner = JpegScanner()

    def _interrupt_blocking(self) -> None:
        proc = self._proc
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _close_resources(self) -> None:
        proc = self._proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                if proc.stdout:
                    proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
        self._proc = None

    def _exhausted(self) -> bool:
        return bool(getattr(self, "_finished_file", False)) and self._is_file

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise SourceError("not_connected", "proceso ffmpeg no iniciado")
        while not self._stop.is_set():
            chunk = proc.stdout.read(4096)
            if not chunk:
                code = proc.poll()
                if self._stop.is_set():
                    return
                if self._is_file and code == 0:
                    self._finished_file = True
                    return
                raise SourceError("ffmpeg_exit", f"ffmpeg termino (codigo {code})")
            for jpeg in self._scanner.feed(chunk):
                try:
                    w, h = jpeg_dimensions(jpeg)
                except ValueError:
                    with self._lock:
                        self._decode_failed += 1
                        self._frames_failed += 1
                    continue
                same = self._note_payload(jpeg)
                self._emit(RawFrame(payload=jpeg, width=w, height=h, fmt="jpeg",
                                    t_origin_us=None, t_err_us=None, same_payload=same))


# --------------------------------------------------------------------------
# Webcam USB/UVC opcional
# --------------------------------------------------------------------------

class UsbCameraSource(VideoSource):
    """Webcam USB/UVC via OpenCV (extra opcional; requiere dispositivo)."""

    kind = "usb"
    protocol = "usb-uvc"
    timing_support = "unknown"

    def __init__(self, *, device: int = 0, width: Optional[int] = None,
                 height: Optional[int] = None, fps: Optional[float] = None, **kw):
        kw.pop("declared_fps", None)
        super().__init__(**kw)
        self.device = int(device)
        self.req_width = width
        self.req_height = height
        self.declared_fps = fps
        self._cap = None

    def _prepare(self) -> SourceInfo:
        try:
            import cv2  # noqa: F401
            import numpy  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable("dependency_missing", f"falta opencv/numpy: {exc}") from exc
        return SourceInfo(kind=self.kind, protocol=self.protocol,
                          description=f"webcam USB indice {self.device}",
                          timing_support=self.timing_support, declared_fps=self.declared_fps,
                          width=self.req_width, height=self.req_height,
                          optional_dependency="opencv-python-headless")

    def _open_connection(self) -> None:
        import cv2
        cap = cv2.VideoCapture(self.device)
        if not cap or not cap.isOpened():
            raise SourceUnavailable("device_unavailable",
                                    f"no se pudo abrir la camara USB {self.device}")
        if self.req_width:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(self.req_width))
        if self.req_height:
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(self.req_height))
        if self.declared_fps:
            cap.set(cv2.CAP_PROP_FPS, float(self.declared_fps))
        self._cap = cap

    def _close_resources(self) -> None:
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:  # noqa: BLE001
                pass
        self._cap = None

    def _read_loop(self) -> None:
        cap = self._cap
        if cap is None:
            raise SourceError("not_connected", "camara USB no abierta")
        while not self._stop.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                raise SourceError("read_failed", "lectura fallida de la camara USB")
            h, w = frame.shape[0], frame.shape[1]
            payload = frame.tobytes()
            same = self._note_payload(payload)
            self._emit(RawFrame(payload=payload, width=w, height=h, fmt="raw_bgr",
                                t_origin_us=None, t_err_us=None, same_payload=same))


# --------------------------------------------------------------------------
# Fabrica y catalogo de adaptadores
# --------------------------------------------------------------------------

SOURCE_FACTORIES = {
    "synthetic": SyntheticSource,
    "mjpeg_http": MjpegHttpSource,
    "snapshot": JpegSnapshotSource,
    "file_video": FileVideoSource,
    "rtsp_ffmpeg": RtspFfmpegSource,
    "usb": UsbCameraSource,
}

# Protocolos con extensibilidad documentada (interfaz lista, sin implementacion).
PLANNED_PROTOCOLS = {
    "webrtc_in": "interfaz preparada: requiere senalizacion y pista de video",
    "mobile_camera": "interfaz preparada: camara movil como fuente push/pull",
    "embedded_camera": "interfaz preparada: camara embarcada (MOV)",
}


def open_source(kind: str, **kwargs) -> VideoSource:
    """Crea y prepara una fuente por tipo. Un tipo desconocido es un error explicito."""
    if kind not in SOURCE_FACTORIES:
        raise SourceError("unknown_source_kind",
                          f"tipo de fuente no soportado: {kind!r} (disponibles: {sorted(SOURCE_FACTORIES)})")
    src = SOURCE_FACTORIES[kind](**kwargs)
    src.open()
    return src


def source_registry() -> dict:
    out = {}
    for kind, cls in SOURCE_FACTORIES.items():
        out[kind] = {"class": cls.__name__, "protocol": cls.protocol,
                     "timing_support": cls.timing_support}
    for kind, note in PLANNED_PROTOCOLS.items():
        out[kind] = {"class": None, "planned": True, "note": note}
    return out
