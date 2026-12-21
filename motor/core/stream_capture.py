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
- El número de hilos del decoder se limita con ``CAP_PROP_N_THREADS``. OpenCV
  crea un pool por captura y con 11 cámaras eso saturaba la CPU (145 hilos en
  producción); un hilo por cámara libera núcleos para la inferencia.
- El backoff es exponencial con **jitter** opcional y sólo se reinicia cuando la
  conexión ha sido estable durante ``stable_reset_s``: un único frame bueno no
  devuelve el lector a reintentos agresivos.
- ``startup_delay_s`` escalona la primera conexión (el runner lo deriva del id)
  para no abrir 11 RTSP en el mismo instante tras un reinicio.
- El valor de ``OPENCV_FFMPEG_CAPTURE_OPTIONS`` se fija UNA vez por proceso.
- `opener`, `clock`, `sleep` y `rng` son inyectables: los tests alimentan frames
  a ritmo controlado sin cámara ni red.
- El bucle interno está factorizado en `_step()`, de modo que los tests pueden
  ejecutar un ciclo determinista sin depender del hilo ni de temporizadores.
- Las métricas viven en un `CaptureMetrics` opcional que también sobrevive a
  reconexiones (contadores, motivos, percentiles de edad y lag).

Nunca se registra la URL completa (lleva credenciales): los errores se sanean con
`motor.stream_camera_worker.sanitize_error`.
"""
from __future__ import annotations

import os
import random
import threading
import time

from motor.stream_camera_worker import sanitize_error
from motor.stream_capture_metrics import CaptureMetrics, decode_efectivo

# Nombre de la variable que OpenCV/FFmpeg leen para las opciones del backend.
_ENV_KEY = "OPENCV_FFMPEG_CAPTURE_OPTIONS"


def _default_opener(url: str, open_timeout_ms: int, read_timeout_ms: int,
                    n_threads: int = 0):
    """Abre RTSP con el backend FFMPEG, timeouts reales y tope de hilos.

    ``n_threads <= 0`` deja que OpenCV elija (comportamiento histórico). Se
    limita porque cada captura crea su propio pool y, con N cámaras, la suma
    satura la CPU antes que la decodificación en sí.
    """
    import cv2

    params = [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(open_timeout_ms),
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(read_timeout_ms),
    ]
    prop_hilos = getattr(cv2, "CAP_PROP_N_THREADS", None)
    if n_threads and n_threads > 0 and prop_hilos is not None:
        params += [prop_hilos, int(n_threads)]
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)


def _probe_metadata(cap) -> dict:
    """Metadatos tolerantes a capturas falsas o incompletas."""
    meta: dict = {"width": 0, "height": 0, "source_fps": 0.0, "codec": ""}
    try:
        import cv2

        meta["width"] = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        meta["height"] = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        meta["source_fps"] = round(float(cap.get(cv2.CAP_PROP_FPS) or 0.0), 2)
    except Exception:  # noqa: BLE001 — una captura falsa puede no tener get()
        return meta
    try:
        import cv2

        fourcc = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
        if fourcc:
            letras = "".join(chr((fourcc >> (8 * i)) & 0xFF) for i in range(4))
            meta["codec"] = decode_efectivo(None, letras)
    except Exception:  # noqa: BLE001
        pass
    return meta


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
        backoff_jitter: float = 0.0,
        stable_reset_s: float = 30.0,
        startup_delay_s: float = 0.0,
        n_threads: int = 0,
        max_read_fps: float = 0.0,
        stage_profiler=None,
        metrics: CaptureMetrics | None = None,
        rng: random.Random | None = None,
        autostart: bool = True,
        name: str = "latest-capture",
    ):
        self.url = url
        self.open_timeout_ms = max(1, int(open_timeout_ms))
        self.read_timeout_ms = max(1, int(read_timeout_ms))
        self.rtsp_transport = str(rtsp_transport or "tcp").lower()
        self.timeout_us = max(0, int(timeout_us))
        self.n_threads = max(0, int(n_threads or 0))
        # Tope opcional de lecturas/decodificaciones por segundo (V3/F1).
        # 0 = sin límite (comportamiento histórico). Si el consumidor procesa
        # como máximo `max_fps` (default 8), leer/decodificar 25 fps solo gasta
        # CPU descartando frames: con 8 fps se conserva el último fotograma
        # con edad < 0,2 s y se decodifica ~3× menos.
        try:
            self.max_read_fps = max(0.0, float(max_read_fps or 0.0))
        except (TypeError, ValueError):
            self.max_read_fps = 0.0
        self.stage_profiler = stage_profiler

        # Sólo gestionamos la variable de entorno cuando usamos el opener real:
        # en tests (opener inyectado) no tocamos el proceso global.
        self._owns_env = opener is None
        self._opener = opener or (
            lambda url, om, rm: _default_opener(url, om, rm, self.n_threads))
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.backoff_s = max(0.0, float(backoff_s))
        self.backoff_max_s = max(self.backoff_s, float(backoff_max_s))
        self.backoff_jitter = max(0.0, min(1.0, float(backoff_jitter)))
        self.stable_reset_s = max(0.0, float(stable_reset_s))
        self.startup_delay_s = max(0.0, float(startup_delay_s))
        self._backoff = self.backoff_s
        self._name = name
        self._stable_since = 0.0
        self._started = False

        # Métricas: propias o inyectadas (el runner pasa una por cámara).
        self.metrics = metrics or CaptureMetrics(
            backend="thread", transport=self.rtsp_transport,
            decoder_threads=self.n_threads)

        # Métricas compatibles con la API histórica.
        self.reconnects = 0
        self.dropped = 0
        self.last_error = ""
        self.last_error_category = ""
        self.last_frame_ts = 0.0
        self.capture_lag_s = 0.0
        self.frames_read = 0
        self.reconnect_reasons: dict[str, int] = {}

        # Estado interno.
        self._cap = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frame = None
        self._frame_ts = 0.0
        self._has_new = False
        self._thread: threading.Thread | None = None
        self._ultimo_inicio_lectura = 0.0

        # Entorno FFmpeg: se fija UNA vez por proceso.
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
        if str(self.url or "").lower().startswith("rtsp://"):
            valor = f"rtsp_transport;{self.rtsp_transport}|timeout;{self.timeout_us}"
        else:
            # HTTP/HTTPS MJPEG (bridge camaraip): rtsp_transport no es una
            # opción válida del protocolo http y puede hacer fallar la apertura.
            valor = f"timeout;{self.timeout_us}"
        if os.environ.get(_ENV_KEY) != valor:
            os.environ[_ENV_KEY] = valor

    # -- control del hilo ----------------------------------------------

    def start(self) -> None:
        """Arranca el hilo lector (idempotente)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=f"{self._name}-reader", daemon=True)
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
        """No hace nada: la opción de FFmpeg es del proceso, no del objeto."""
        return None

    # -- bucle interno --------------------------------------------------

    def _loop(self) -> None:
        try:
            # Arranque escalonado: tras un reinicio del servicio, 11 aperturas
            # simultáneas saturan red y decoder. El retraso es interrumpible.
            if self.startup_delay_s > 0:
                if self._sleep is time.sleep:
                    self._stop.wait(self.startup_delay_s)
                else:
                    self._sleep(self.startup_delay_s)
            while not self._stop.is_set():
                try:
                    if self.max_read_fps > 0:
                        self._esperar_intervalo_lectura()
                    self._step()
                except Exception as exc:  # noqa: BLE001 — nunca matar el hilo
                    self._mark_error(exc)
                    self._release_cap()
                    self.reconnects += 1
                    self.metrics.disconnect(sanitize_error(exc, None),
                                            count_category=False)
                    self._registrar_corte()
                    self._wait_backoff()
        finally:
            # La captura se libera SIEMPRE desde el hilo que la usó: hacerlo
            # desde `stop()` mientras el hilo está en `read()` abortaba el
            # proceso en OpenCV/FFmpeg.
            self._release_cap()

    def _mark_error(self, exc: BaseException) -> None:
        self.last_error = sanitize_error(exc, self.url)
        self.metrics.error(self.last_error)
        self.last_error_category = self.metrics.last_error_category

    def _esperar_intervalo_lectura(self) -> None:
        """Throttle opcional de lecturas (V3/F1) para no decodificar de más.

        Mantiene la separación mínima de ``1/max_read_fps`` entre inicios de
        lectura. Es interrumpible por ``stop()`` y usa el reloj inyectado
        (determinista en tests).
        """
        intervalo = 1.0 / self.max_read_fps
        ahora = float(self._clock())
        if self._ultimo_inicio_lectura > 0.0:
            espera = intervalo - (ahora - self._ultimo_inicio_lectura)
            if espera > 0 and not self._stop.is_set():
                if self._sleep is time.sleep:
                    self._stop.wait(espera)
                else:
                    self._sleep(espera)
        self._ultimo_inicio_lectura = float(self._clock())

    def _prof_marca(self):
        """Marca (wall, cpu, profiler) o ``None`` si el perfilado está apagado."""
        prof = self.stage_profiler
        if prof is None or not getattr(prof, "enabled", False):
            return None
        from motor.core.profiling import cpu_now

        return (time.perf_counter(), cpu_now(), prof)

    @staticmethod
    def _prof_fin(marca, stage: str) -> None:
        if marca is None:
            return
        from motor.core.profiling import cpu_now

        t_wall, t_cpu, prof = marca
        prof.add(stage, time.perf_counter() - t_wall,
                 cpu_now() - t_cpu)

    def _step(self) -> bool:
        """Ejecuta UN ciclo de lectura. Devuelve True si publicó un fotograma.

        Público de facto para tests: permite avanzar la máquina de estados de
        forma determinista, sin depender del hilo ni de temporizadores reales.
        """
        if self._stop.is_set():
            return False

        if self._cap is None and not self._open():
            return False

        marca = self._prof_marca()
        try:
            ok, frame = self._cap.read()
        except Exception as exc:  # noqa: BLE001
            ok, frame = False, None
            self._mark_error(exc)
        finally:
            self._prof_fin(marca, "rtsp_read")

        if not ok or frame is None:
            if not self.last_error:
                self.last_error = "lectura RTSP vacía"
                self.last_error_category = "empty_read"
            self.metrics.read_failure(self.last_error, self.last_error_category)
            self._release_cap()
            self.reconnects += 1
            cat = self.last_error_category or "unknown"
            self.reconnect_reasons[cat] = self.reconnect_reasons.get(cat, 0) + 1
            self.metrics.disconnect(self.last_error, cat, count_category=False)
            self._registrar_corte()
            self._wait_backoff()
            return False

        self._publish(frame)
        return True

    def _open(self) -> bool:
        # Fijar las opciones FFmpeg ANTES de abrir. Se hace en cada apertura
        # (no solo al construir) para que una reconexión no pierda el TCP.
        self._apply_env()
        self.metrics.open_attempt()
        cap = None
        marca = self._prof_marca()
        try:
            cap = self._opener(
                self.url, self.open_timeout_ms, self.read_timeout_ms)
            if cap is None or not getattr(cap, "isOpened", lambda: True)():
                raise RuntimeError("no se pudo abrir la fuente RTSP")
        except Exception as exc:  # noqa: BLE001
            self.last_error = sanitize_error(exc, self.url)
            self.metrics.open_failure(self.last_error)
            self.last_error_category = self.metrics.last_error_category
            self.reconnects += 1
            self.reconnect_reasons[self.last_error_category] = \
                self.reconnect_reasons.get(self.last_error_category, 0) + 1
            self.metrics.disconnect(self.last_error, self.last_error_category,
                                    count_category=False)
            self._registrar_corte()
            if cap is not None:
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass
            self._wait_backoff()
            return False
        finally:
            self._prof_fin(marca, "rtsp_open")
        self._cap = cap
        self.last_error = ""
        self.last_error_category = ""
        meta = _probe_metadata(cap)
        self.metrics.open_success(
            width=meta["width"], height=meta["height"],
            source_fps=meta["source_fps"], codec=meta["codec"])
        self._stable_since = 0.0
        return True

    def _publish(self, frame) -> None:
        ts = float(self._clock())
        with self._cond:
            # Si el consumidor no ha recogido todavía el anterior, éste lo
            # sustituye: eso es exactamente el retraso que queremos descartar.
            if self._has_new:
                self.dropped += 1
                self.metrics.frame_replaced()
            self._frame = frame
            self._frame_ts = ts
            self._has_new = True
            self.frames_read += 1
            self.last_frame_ts = ts
            self.last_error = ""
            self.last_error_category = ""
            self._cond.notify_all()
        self.metrics.frame_decoded(ts_capture=ts)
        # Backoff: sólo se reinicia cuando la conexión lleva ``stable_reset_s``
        # estable. Un único frame bueno no devuelve a reintentos agresivos.
        if self._stable_since <= 0:
            self._stable_since = ts
        elif (ts - self._stable_since) >= self.stable_reset_s:
            self._backoff = self.backoff_s

    def _release_cap(self) -> None:
        cap = self._cap
        self._cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass

    def _registrar_corte(self) -> None:
        """Cierra el tramo conectado; reinicia el backoff sólo si fue estable."""
        if (self._stable_since
                and (self._clock() - self._stable_since) >= self.stable_reset_s):
            self._backoff = self.backoff_s
        self._stable_since = 0.0

    def _wait_backoff(self) -> None:
        """Espera el backoff actual (interrumpible) y lo duplica hasta el tope."""
        seconds = self._backoff
        if seconds > 0 and self.backoff_jitter > 0:
            delta = seconds * self.backoff_jitter
            seconds = max(0.0, seconds + self._rng.uniform(-delta, delta))
        if seconds > 0 and not self._stop.is_set():
            # `time.sleep` real se espera sobre el Event para cortar al instante
            # cuando llega stop(); un sleep inyectado se usa tal cual (tests).
            if self._sleep is time.sleep:
                self._stop.wait(seconds)
            else:
                self._sleep(seconds)
        self._backoff = min(max(self._backoff * 2.0, self.backoff_s),
                            self.backoff_max_s)
        self._stable_since = 0.0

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
        self.metrics.frame_delivered(lag_s=self.capture_lag_s)
        return (True, frame, ts, dropped)

    # -- introspección --------------------------------------------------

    def stats(self) -> dict:
        base = {
            "reconnects": int(self.reconnects),
            "dropped": int(self.dropped),
            "frames_read": int(self.frames_read),
            "last_error": self.last_error,
            "last_error_category": self.last_error_category,
            "last_frame_ts": self.last_frame_ts or None,
            "capture_lag_s": round(float(self.capture_lag_s), 3),
            "transport": self.rtsp_transport,
            "decoder_threads": self.n_threads,
            "max_read_fps": self.max_read_fps,
            "reconnect_reasons": dict(sorted(self.reconnect_reasons.items())),
        }
        prof = self.stage_profiler
        if prof is not None and getattr(prof, "enabled", False):
            base["stage_profile"] = prof.snapshot()
        try:
            base.update(self.metrics.snapshot())
        except Exception:  # noqa: BLE001 — el estado nunca debe romper el lector
            pass
        return base
