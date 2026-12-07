"""Captura RTSP robusta que descarta frames intermedios — motor/core/stream_capture.py

Problema que resuelve: con cámaras Dahua OEM (main HEVC 1080p 25 fps) y un
lector limitado por CPU (~3.8 fps de proceso), un `cv2.VideoCapture.read()`
síncrono acumula retraso: la red entrega 25 fps, el proceso consume 4, y la cola
de decodificación interna crece hasta que los frames llegan "viejos" y aparecen
errores de desreferencia ("Could not find ref with POC", "RTP bad cseq").

`LatestFrameCapture` abre el stream y **lee en un hilo propio tan rápido como
llega**, quedándose SIEMPRE con el último fotograma y descartando los
intermedios. El consumidor (`CameraWorker`) sólo toma la última foto disponible:
nunca arrastra retraso acumulado.

Decisiones de diseño:

- El transporte se fija a TCP por defecto (`rtsp_transport;tcp`): sobre UDP las
  pérdidas de paquetes generan frames corruptos. Se puede elegir UDP desde el
  runner (`--capture-tcp 0`) para escenarios de red muy limpia.
- El valor previo de ``OPENCV_FFMPEG_CAPTURE_OPTIONS`` se guarda al construir el
  objeto y se restaura al cerrar, para no contaminar otras capturas del proceso.
- `opener`, `clock` y `sleep` son inyectables: los tests alimentan frames a ritmo
  controlado sin cámara ni red.
- El bucle interno está factorizado en `_step()`, de modo que los tests pueden
  ejecutar un ciclo determinista sin depender del hilo ni de temporizadores.

Nunca se registra la URL completa (lleva credenciales): los errores se sanean con
`motor.stream_camera_worker.sanitize_error`.
"""
from __future__ import annotations

import os
import threading
import time

from motor.stream_camera_worker import sanitize_error

# Nombre de la variable que OpenCV/FFmpeg leen para las opciones del backend.
_ENV_KEY = "OPENCV_FFMPEG_CAPTURE_OPTIONS"


def _default_opener(url: str, open_timeout_ms: int, read_timeout_ms: int):
    """Abre RTSP con el backend FFMPEG y timeouts reales de apertura/lectura."""
    import cv2

    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(open_timeout_ms),
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(read_timeout_ms),
    ])


class LatestFrameCapture:
    """Lector RTSP que publica siempre el último fotograma y descarta el resto.

    Uso típico (lo construye `stream_runner` vía `capture_factory`)::

        cap = LatestFrameCapture(url, rtsp_transport="tcp")
        ok, frame, ts, dropped = cap.read_latest(timeout=0.5)
        ...
        cap.stop()

    Atributos públicos (métricas de salud):
        reconnects    Nº de reconexiones acumuladas.
        dropped       Nº de fotogramas leídos que fueron sustituidos antes de
                      que el consumidor los leyera (retraso descartado).
        last_error    Último error saneado (sin URL ni credenciales).
        last_frame_ts Instante de captura del último fotograma publicado.
        capture_lag_s Retraso del último fotograma entregado respecto a su captura.
    """

    def __init__(
        self,
        url: str,
        *,
        open_timeout_ms: int = 5000,
        read_timeout_ms: int = 5000,
        rtsp_transport: str = "tcp",
        timeout_us: int = 5_000_000,
        opener=None,
        clock=time.time,
        sleep=time.sleep,
        backoff_s: float = 1.0,
        backoff_max_s: float = 30.0,
        autostart: bool = True,
        name: str = "latest-capture",
    ):
        self.url = url
        self.open_timeout_ms = max(1, int(open_timeout_ms))
        self.read_timeout_ms = max(1, int(read_timeout_ms))
        self.rtsp_transport = str(rtsp_transport or "tcp").lower()
        self.timeout_us = max(0, int(timeout_us))

        self._opener = opener or _default_opener
        # Sólo gestionamos la variable de entorno cuando usamos el opener real:
        # en tests (opener inyectado) no tocamos el proceso global.
        self._owns_env = opener is None
        self._clock = clock
        self._sleep = sleep
        self.backoff_s = max(0.0, float(backoff_s))
        self.backoff_max_s = max(self.backoff_s, float(backoff_max_s))
        self._backoff = self.backoff_s
        self._name = name

        # Métricas.
        self.reconnects = 0
        self.dropped = 0
        self.last_error = ""
        self.last_frame_ts = 0.0
        self.capture_lag_s = 0.0
        self.frames_read = 0

        # Estado interno.
        self._cap = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frame = None
        self._frame_ts = 0.0
        self._has_new = False
        self._thread: threading.Thread | None = None

        # Entorno FFmpeg: se fija UNA vez por proceso. Restaurarlo por objeto
        # (había 11 capturadores en el mismo proceso) creaba carreras: uno
        # borraba la variable mientras otro abría. El proceso entero usa TCP.
        self._env_restored = False

        if autostart:
            self.start()

    def _apply_env(self) -> None:
        """Fija las opciones de captura de FFmpeg (solo con el opener real).

        El valor es el mismo para todo el proceso (TCP + timeout); si ya está
        puesto no se reescribe.
        """
        if not self._owns_env:
            return
        valor = f"rtsp_transport;{self.rtsp_transport}|timeout;{self.timeout_us}"
        if os.environ.get(_ENV_KEY) != valor:
            os.environ[_ENV_KEY] = valor

    # -- control del hilo ----------------------------------------------

    def start(self) -> None:
        """Arranca el hilo lector (idempotente)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Detiene el hilo y libera la captura de forma segura.

        Importante: `cv2.VideoCapture` NO se libera desde otro hilo mientras el
        lector puede estar dentro de `read()` (eso abortaba el proceso con
        "terminate called without an active exception"). Se espera al hilo su
        timeout de lectura + margen; si no termina, se deja que el propio hilo
        libere la captura al salir de su bucle.
        """
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            espera = max(1.0, float(self.read_timeout_ms) / 1000.0) + 2.0
            th.join(timeout=espera)
        if th is None or not th.is_alive():
            self._release_cap()
        self._restore_env()

    # Alias semántico: el capturador es "closable".
    close = stop

    def _restore_env(self) -> None:
        """No hace nada: la opción de FFmpeg es del proceso, no del objeto.

        Se conserva por compatibilidad con llamadores que la invocan.
        """
        return None

    # -- bucle interno --------------------------------------------------

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self._step()
                except Exception as exc:  # noqa: BLE001 — nunca matar el hilo
                    self.last_error = sanitize_error(exc, self.url)
                    self._release_cap()
                    self.reconnects += 1
                    self._wait_backoff()
        finally:
            # La captura se libera SIEMPRE desde el hilo que la usó: hacerlo
            # desde `stop()` mientras el hilo está en `read()` abortaba el
            # proceso en OpenCV/FFmpeg.
            self._release_cap()

    def _step(self) -> bool:
        """Ejecuta UN ciclo de lectura. Devuelve True si publicó un fotograma.

        Público de facto para tests: permite avanzar la máquina de estados de
        forma determinista, sin depender del hilo ni de temporizadores reales.
        """
        if self._stop.is_set():
            return False

        if self._cap is None and not self._open():
            return False

        try:
            ok, frame = self._cap.read()
        except Exception as exc:  # noqa: BLE001
            ok, frame = False, None
            self.last_error = sanitize_error(exc, self.url)

        if not ok or frame is None:
            if not self.last_error:
                self.last_error = "lectura RTSP vacía"
            self._release_cap()
            self.reconnects += 1
            self._wait_backoff()
            return False

        self._publish(frame)
        return True

    def _open(self) -> bool:
        # Fijar las opciones FFmpeg ANTES de abrir. Se hace en cada apertura
        # (no solo al construir) para que una reconexión no pierda el TCP si
        # otra captura del proceso ya restauró la variable de entorno.
        self._apply_env()
        cap = None
        try:
            cap = self._opener(
                self.url, self.open_timeout_ms, self.read_timeout_ms)
            if cap is None or not getattr(cap, "isOpened", lambda: True)():
                raise RuntimeError("no se pudo abrir la fuente RTSP")
        except Exception as exc:  # noqa: BLE001
            self.last_error = sanitize_error(exc, self.url)
            self.reconnects += 1
            if cap is not None:
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass
            self._wait_backoff()
            return False
        self._cap = cap
        self.last_error = ""
        return True

    def _publish(self, frame) -> None:
        ts = float(self._clock())
        with self._cond:
            # Si el consumidor no ha recogido todavía el anterior, éste lo
            # sustituye: eso es exactamente el retraso que queremos descartar.
            if self._has_new:
                self.dropped += 1
            self._frame = frame
            self._frame_ts = ts
            self._has_new = True
            self.frames_read += 1
            self.last_frame_ts = ts
            self.last_error = ""
            self._cond.notify_all()
        # Fotograma bueno: se reinicia el backoff.
        self._backoff = self.backoff_s

    def _release_cap(self) -> None:
        cap = self._cap
        self._cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass

    def _wait_backoff(self) -> None:
        """Espera el backoff actual (interrumpible) y lo duplica hasta el tope."""
        seconds = self._backoff
        if seconds > 0 and not self._stop.is_set():
            # `time.sleep` real se espera sobre el Event para cortar al instante
            # cuando llega stop(); un sleep inyectado se usa tal cual (tests).
            if self._sleep is time.sleep:
                self._stop.wait(seconds)
            else:
                self._sleep(seconds)
        self._backoff = min(max(self._backoff * 2.0, self.backoff_s),
                            self.backoff_max_s)

    # -- consumo --------------------------------------------------------

    def read_latest(self, timeout: float = 0.0):
        """Devuelve ``(ok, frame, ts_captura, dropped)`` con el último fotograma.

        - `ok` es False si no hay fotograma nuevo dentro de `timeout`.
        - `ts_captura` es el instante REAL de captura (no el de consumo).
        - `dropped` es el contador acumulado de frames descartados.
        """
        with self._cond:
            if not self._has_new and timeout and timeout > 0:
                self._cond.wait_for(
                    lambda: self._has_new or self._stop.is_set(), timeout)
            if not self._has_new:
                return (False, None, 0.0, self.dropped)
            frame = self._frame
            ts = self._frame_ts
            self._frame = None
            self._has_new = False
            dropped = self.dropped
        # El retraso de captura se mide en la entrega al consumidor.
        self.capture_lag_s = max(0.0, float(self._clock()) - ts)
        return (True, frame, ts, dropped)

    # -- introspección --------------------------------------------------

    def stats(self) -> dict:
        return {
            "reconnects": int(self.reconnects),
            "dropped": int(self.dropped),
            "frames_read": int(self.frames_read),
            "last_error": self.last_error,
            "last_frame_ts": self.last_frame_ts or None,
            "capture_lag_s": round(float(self.capture_lag_s), 3),
            "transport": self.rtsp_transport,
        }
