"""Métricas de captura RTSP por cámara — motor/stream_capture_metrics.py

Modelo puro (sin OpenCV, sin procesos) que acumula y resume el estado de un
capturador. Lo usan los dos backends:

- ``thread``: ``LatestFrameCapture`` alimenta los contadores directamente.
- ``isolated``: el proceso hijo envía totales periódicos y el padre los aplica.

El objeto vive en el PADRE (supervisor), de modo que los acumulados sobreviven
al reinicio del decodificador de una cámara: ``child_restart_count`` y
``reconnect_count`` no vuelven a cero cuando muere un hijo.

Decisiones:

- Las tasas se calculan con muestras ``(ts, total)`` y una ventana deslizante,
  no con contadores que se reinician. Así ``decoded_fps`` es estable aunque el
  productor envíe totales cada 0,5 s.
- Los percentiles usan una ventana acotada de tiempo y número de muestras:
  nunca una lista ilimitada.
- ``classify_error`` no conserva el texto completo: sólo una categoría estable
  y un mensaje saneado y truncado (sin URL ni credenciales).

Nunca se registra la URL RTSP: el saneador replica la política de
``motor.stream_camera_worker.sanitize_error`` y de ``tools/camaras_dahua.py``.
"""
from __future__ import annotations

import collections
import re
import threading
import time

#: Ventanas de tasa expuestas en el estado (segundos).
DEFAULT_WINDOWS: tuple[float, ...] = (15.0, 60.0)

#: Ventana máxima de muestras que se conserva en memoria.
_MAX_SAMPLE_AGE_S = 180.0

_URL_RE = re.compile(r"(?:rtsp|https?)://[^\s'\"<>]+", re.IGNORECASE)

#: Categorías estables. El orden importa: la primera coincidencia gana, así que
#: las familias HEVC van antes que el genérico ``decode_error``.
ERROR_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("hevc_split_nal", re.compile(
        r"error splitting the input into nal units|split the input into nal",
        re.IGNORECASE)),
    ("hevc_missing_ref", re.compile(
        r"could not find ref with poc|ref with poc|reference frame",
        re.IGNORECASE)),
    # Anomalías de secuencia HEVC que preceden a un cuelgue del decoder:
    # la cámara reordena/duplica POC o pierde la primera slice del frame.
    ("hevc_poc_duplicate", re.compile(
        r"duplicate poc|poc .* in a sequence", re.IGNORECASE)),
    ("hevc_slice_missing", re.compile(
        r"first slice in a frame missing|slice in a frame missing",
        re.IGNORECASE)),
    ("hevc_cu_qp", re.compile(r"cu_qp", re.IGNORECASE)),
    ("rtp_sequence", re.compile(
        r"bad cseq|rtp:\s*missed|rtp:\s*too short|wrong rtp|rtp:\s*pt=",
        re.IGNORECASE)),
    ("connection_refused", re.compile(
        r"connection refused|no route to host", re.IGNORECASE)),
    ("connection_reset", re.compile(
        r"connection reset|broken pipe|\\beof\\b|end of file", re.IGNORECASE)),
    ("read_timeout", re.compile(
        r"timed out|timeout|operation would block|resource temporarily",
        re.IGNORECASE)),
    ("decode_error", re.compile(
        r"error while decoding|decode_slice_header|invalid nal|"
        r"corrupt|non-existing pps|no frame!",
        re.IGNORECASE)),
)

#: Categorías de fallo de protocolo que no provienen de stderr.
KNOWN_CATEGORIES = (
    "open_timeout",
    "read_timeout",
    "empty_read",
    "connection_refused",
    "connection_reset",
    "rtp_sequence",
    "hevc_split_nal",
    "hevc_missing_ref",
    "hevc_cu_qp",
    "hevc_poc_duplicate",
    "hevc_slice_missing",
    "decode_error",
    "child_exit",
    "open_failed",
    "unknown",
)


def sanitize_message(text: object, limit: int = 200) -> str:
    """Texto corto sin URLs (que pueden llevar ``usuario:contraseña``)."""
    raw = " ".join(str(text or "").split())
    return _URL_RE.sub("<url>", raw)[:limit]


def classify_error(message: object) -> str:
    """Categoría estable de un mensaje de FFmpeg/OpenCV (o ``unknown``)."""
    text = str(message or "")
    if not text:
        return "unknown"
    for categoria, patron in ERROR_PATTERNS:
        if patron.search(text):
            return categoria
    return "unknown"


def decode_efectivo(generic: str | None, fourcc: str | None = None,
                    codec_name: str | None = None) -> str:
    """Nombre de códec legible a partir de lo que exponga el backend.

    OpenCV no siempre informa del códec (RTSP suele dejarlo vacío o con el tag
    ``hvc1``/``avc1``). Se prioriza el nombre de ffmpeg si existe.
    """
    for valor in (codec_name, generic, fourcc):
        if not valor:
            continue
        limpio = str(valor).strip().upper().replace(".", "")
        if not limpio or limpio in {"0", "UNKNOWN", "NONE"}:
            continue
        if limpio in {"HVC1", "HEV1", "H265", "HEVC"}:
            return "H.265"
        if limpio in {"AVC1", "H264", "X264"}:
            return "H.264"
        return str(valor).strip()[:24]
    return ""


class _SampleRate:
    """Tasa a partir de muestras ``(ts, total)`` con ventana deslizante."""

    def __init__(self, window_s: float, max_age_s: float = _MAX_SAMPLE_AGE_S):
        self.window_s = max(1.0, float(window_s))
        self.max_age_s = max(self.window_s, float(max_age_s))
        self._samples: collections.deque[tuple[float, float]] = collections.deque()

    def add(self, ts: float, total: float) -> None:
        self._samples.append((float(ts), float(total)))
        self._trim(float(ts))

    def _trim(self, now: float) -> None:
        limite = now - self.max_age_s
        while len(self._samples) > 2 and self._samples[0][0] < limite:
            self._samples.popleft()

    def rate(self, now: float | None = None) -> float | None:
        """Frames por segundo en la ventana, o ``None`` sin datos bastante."""
        if len(self._samples) < 2:
            return None
        now = self._samples[-1][0] if now is None else float(now)
        ts_new, total_new = self._samples[-1]
        inicio = now - self.window_s
        base = self._samples[0]
        for muestra in self._samples:
            if muestra[0] <= inicio:
                base = muestra
            else:
                break
        dt = ts_new - base[0]
        if dt <= 0:
            return None
        delta = total_new - base[1]
        if delta < 0:  # contador reiniciado (hijo nuevo): ventana aún inválida
            return None
        return round(delta / dt, 2)


class _Percentiles:
    """p50/p95 de una magnitud en una ventana acotada."""

    def __init__(self, max_age_s: float = 60.0, max_len: int = 4096):
        self.max_age_s = float(max_age_s)
        self.max_len = max(16, int(max_len))
        self._samples: collections.deque[tuple[float, float]] = collections.deque()

    def add(self, ts: float, valor: float) -> None:
        self._samples.append((float(ts), float(valor)))
        limite = ts - self.max_age_s
        while self._samples and self._samples[0][0] < limite:
            self._samples.popleft()
        while len(self._samples) > self.max_len:
            self._samples.popleft()

    def percentile(self, p: float) -> float | None:
        if not self._samples:
            return None
        vals = sorted(v for _, v in self._samples)
        k = max(0, min(len(vals) - 1, int(round((len(vals) - 1) * float(p)))))
        return round(vals[k], 3)


class CaptureMetrics:
    """Acumulados y resumen público de una cámara (thread-safe)."""

    def __init__(self, *, clock=time.monotonic, wall_clock=time.time,
                 windows: tuple[float, ...] = DEFAULT_WINDOWS,
                 backend: str = "thread", transport: str = "tcp",
                 profile: str = "", decoder_threads: int = 0):
        self._clock = clock
        self._wall = wall_clock
        self._lock = threading.Lock()
        self.windows = tuple(float(w) for w in windows) or DEFAULT_WINDOWS
        self.backend = str(backend or "thread")
        self.transport = str(transport or "tcp").lower()
        self.profile = str(profile or "")
        self.decoder_threads = max(0, int(decoder_threads or 0))

        # Estado de conexión.
        self.state = "starting"
        self.connected_since = 0.0
        self.connected_total_s = 0.0
        self.last_disconnect_at = 0.0
        self.last_frame_mono = 0.0
        self.last_frame_wall = 0.0
        self.first_frame_mono = 0.0
        self.launched_at = 0.0
        self.time_to_first_frame_s: float | None = None
        self.current_connected_s = 0.0

        # Contadores monotónicos.
        self.open_attempts = 0
        self.open_failures = 0
        self.successful_opens = 0
        self.frames_decoded = 0
        # Offsets para cuando el productor (hijo) reinicia sus contadores: el
        # total efectivo es ``offset + total_del_productor``.
        self._decoded_offset = 0
        self._child_decoded_last = 0
        self.frames_delivered = 0
        self.frames_replaced = 0
        self.read_failures = 0
        self.decode_errors = 0
        self.reconnect_count = 0
        self.child_restart_count = 0
        self.child_exit_count = 0
        self.stderr_suppressed = 0
        self.format_changes = 0

        self.reconnect_reasons: dict[str, int] = {}
        self.errors_by_category: dict[str, int] = {}
        # Bases del productor (hijo) para calcular deltas al fusionar stats.
        self._child_totals: dict[str, int] = {}
        self._child_reasons: dict[str, int] = {}
        self._child_categories: dict[str, int] = {}

        self.last_error = ""
        self.last_error_category = ""
        self.last_error_wall = 0.0

        # Metadatos efectivos.
        self.width = 0
        self.height = 0
        self.source_fps = 0.0
        self.codec = ""

        # Tasas y percentiles.
        self._decoded_rate = {w: _SampleRate(w) for w in self.windows}
        self._delivered_rate = {w: _SampleRate(w) for w in self.windows}
        self._age_p = _Percentiles()
        self._lag_p = _Percentiles()
        self.capture_lag_s = 0.0
        self.frame_age_s: float | None = None

    # -- eventos ---------------------------------------------------------

    def launched(self) -> None:
        with self._lock:
            self.launched_at = self._clock()
            self.state = "connecting"

    def open_attempt(self) -> None:
        with self._lock:
            self.open_attempts += 1
            self.state = "connecting"

    def open_success(self, *, width: int = 0, height: int = 0,
                     source_fps: float = 0.0, codec: str = "") -> None:
        with self._lock:
            self.successful_opens += 1
            self.state = "streaming"
            self.connected_since = self._clock()
            if width > 0:
                self.width = int(width)
            if height > 0:
                self.height = int(height)
            if source_fps and float(source_fps) > 0:
                self.source_fps = round(float(source_fps), 2)
            if codec:
                self.codec = str(codec)
            self.last_error = ""
            self.last_error_category = ""

    def frame_decoded(self, total: int | None = None,
                      ts_capture: float | None = None) -> None:
        """Un frame salió del decoder. ``total`` permite al hijo mandar totales.

        Si el total recibido es menor que el último (el proceso hijo se
        reinició), se acumula el tramo previo en ``_decoded_offset`` para que
        las tasas y el acumulado nunca retrocedan.
        """
        with self._lock:
            now = self._clock()
            if total is None:
                self.frames_decoded += 1
            else:
                total = max(0, int(total))
                if total < self._child_decoded_last:
                    self._decoded_offset += self._child_decoded_last
                self._child_decoded_last = total
                self.frames_decoded = self._decoded_offset + total
            for r in self._decoded_rate.values():
                r.add(now, self.frames_decoded)
            if self.connected_since and self.state not in ("streaming",):
                self.state = "streaming"
            if not self.first_frame_mono:
                self.first_frame_mono = now
                if self.launched_at:
                    self.time_to_first_frame_s = round(now - self.launched_at, 3)
            self.last_frame_mono = now
            self.current_connected_s = round(now - self.connected_since, 3) \
                if self.connected_since else 0.0
            ts = float(ts_capture) if ts_capture else self._wall()
            self.last_frame_wall = ts
            edad = max(0.0, self._wall() - ts)
            self.frame_age_s = round(edad, 3)
            self._age_p.add(now, edad)

    def frame_delivered(self, *, lag_s: float | None = None) -> None:
        with self._lock:
            now = self._clock()
            self.frames_delivered += 1
            for r in self._delivered_rate.values():
                r.add(now, self.frames_delivered)
            if lag_s is not None:
                self.capture_lag_s = round(max(0.0, float(lag_s)), 3)
                self._lag_p.add(now, self.capture_lag_s)

    def frame_replaced(self, count: int = 1) -> None:
        with self._lock:
            self.frames_replaced += max(1, int(count or 1))

    def disconnect(self, reason: str, category: str = "",
                   count_category: bool = True) -> None:
        """Corte o reconexión: acumula motivo y cierra el tramo conectado.

        ``count_category=False`` evita doble conteo cuando el fallo ya se
        registró con ``read_failure``/``open_failure``/``error``.
        """
        with self._lock:
            now = self._clock()
            motivo = str(reason or "desconocido")[:48]
            cat = str(category or classify_error(reason))
            self.reconnect_count += 1
            # Se agrupa por CATEGORÍA (no por texto): el mensaje exacto cambia
            # entre reintentos y como clave fragmentaría el resumen.
            self.reconnect_reasons[cat] = self.reconnect_reasons.get(cat, 0) + 1
            if count_category:
                self.errors_by_category[cat] = \
                    self.errors_by_category.get(cat, 0) + 1
            if self.connected_since:
                self.connected_total_s += max(0.0, now - self.connected_since)
            self.connected_since = 0.0
            self.current_connected_s = 0.0
            self.last_disconnect_at = now
            self.state = "backoff"

    def reconnect(self) -> None:
        """Intento de reconexión programado (no implica error nuevo)."""
        with self._lock:
            self.reconnect_count += 1

    def open_failure(self, message: object, category: str = "") -> None:
        """Apertura fallida: NO es un error de decoder (no toca decode_errors)."""
        texto = sanitize_message(message) or "apertura fallida"
        cat = str(category or classify_error(texto))
        if cat == "unknown":
            cat = "open_failed"
        with self._lock:
            self.open_failures += 1
            self.errors_by_category[cat] = self.errors_by_category.get(cat, 0) + 1
            self.last_error = texto
            self.last_error_category = cat
            self.last_error_wall = self._wall()
            self.state = "backoff"

    def error(self, message: object, category: str | None = None) -> None:
        """Error de decoder/lectura ya saneado para el estado público."""
        texto = sanitize_message(message)
        cat = str(category or classify_error(texto))
        with self._lock:
            self.decode_errors += 1
            self.errors_by_category[cat] = self.errors_by_category.get(cat, 0) + 1
            self.last_error = texto
            self.last_error_category = cat
            self.last_error_wall = self._wall()

    def read_failure(self, message: object = "", category: str = "") -> None:
        """Lectura vacía o fallida: cuenta ``read_failures`` (no decode_errors)."""
        texto = sanitize_message(message) if message else ""
        cat = str(category or ("empty_read" if not texto
                               else classify_error(texto)))
        with self._lock:
            self.read_failures += 1
            self.errors_by_category[cat] = self.errors_by_category.get(cat, 0) + 1
            if texto:
                self.last_error = texto
                self.last_error_category = cat
                self.last_error_wall = self._wall()

    def child_exit(self, code: int | None = None) -> None:
        with self._lock:
            self.child_exit_count += 1
            self.state = "failed"
            self.errors_by_category["child_exit"] = \
                self.errors_by_category.get("child_exit", 0) + 1
            if code is not None:
                self.last_error = f"capturador terminó (código {code})"
                self.last_error_category = "child_exit"

    def child_restart(self) -> None:
        with self._lock:
            self.child_restart_count += 1

    def format_change(self, *, width: int = 0, height: int = 0,
                      source_fps: float = 0.0, codec: str = "") -> None:
        with self._lock:
            self.format_changes += 1
            if width > 0:
                self.width = int(width)
            if height > 0:
                self.height = int(height)
            if source_fps and float(source_fps) > 0:
                self.source_fps = round(float(source_fps), 2)
            if codec:
                self.codec = str(codec)

    def suppress_stderr(self, count: int = 1) -> None:
        with self._lock:
            self.stderr_suppressed += max(0, int(count))

    def merge_child_stats(self, stats: dict) -> None:
        """Fusiona un snapshot del productor (hijo) sin dobles conteos.

        Los totales del hijo pueden reiniciarse si el proceso muere; se
        detecta por un contador que retrocede y se reinician las bases, de modo
        que los acumulados del padre nunca mienten. Los frames decodificados se
        aplican como total monótono (con rebase interno).
        """
        if not isinstance(stats, dict):
            return
        reconnect = int(stats.get("reconnects") or stats.get("reconnect_count") or 0)
        reads = int(stats.get("read_failures") or 0)
        errors = int(stats.get("decode_errors") or 0)
        opens = int(stats.get("open_attempts") or 0)
        open_failures = int(stats.get("open_failures") or 0)
        frames = int(stats.get("frames_read") or stats.get("decoded_total") or 0)

        with self._lock:
            reinicio = (frames < self._child_totals.get("frames", 0)
                        or reconnect < self._child_totals.get("reconnect", 0))
            if reinicio:
                self._child_totals.clear()
                self._child_reasons.clear()
                self._child_categories.clear()

            def delta(clave: str, actual: int) -> int:
                previo = self._child_totals.get(clave)
                self._child_totals[clave] = actual
                return actual if previo is None else max(0, actual - previo)

            self.reconnect_count += delta("reconnect", reconnect)
            self.open_failures += delta("open_failures", open_failures)
            self.read_failures += delta("reads", reads)
            self.decode_errors += delta("errors", errors)
            self.open_attempts += delta("opens", opens)
            delta("frames", frames)

            for clave, valor in (stats.get("errors_by_category") or {}).items():
                clave = str(clave)
                actual = int(valor or 0)
                previo = self._child_categories.get(clave, 0)
                self._child_categories[clave] = actual
                if actual > previo:
                    self.errors_by_category[clave] = \
                        self.errors_by_category.get(clave, 0) + (actual - previo)

            for clave, valor in (stats.get("reconnect_reasons") or {}).items():
                clave = str(clave)
                actual = int(valor or 0)
                previo = self._child_reasons.get(clave, 0)
                self._child_reasons[clave] = actual
                if actual > previo:
                    self.reconnect_reasons[clave] = \
                        self.reconnect_reasons.get(clave, 0) + (actual - previo)

            if stats.get("width"):
                self.width = int(stats["width"])
            if stats.get("height"):
                self.height = int(stats["height"])
            if stats.get("source_fps"):
                self.source_fps = round(float(stats["source_fps"]), 2)
            if stats.get("codec"):
                self.codec = str(stats["codec"])
            if stats.get("state"):
                estado = str(stats["state"])
                self.state = estado
                if estado == "streaming" and not self.connected_since:
                    self.connected_since = self._clock()
            texto_error = sanitize_message(stats.get("last_error") or "")
            if texto_error:
                self.last_error = texto_error
                self.last_error_category = str(
                    stats.get("last_error_category") or classify_error(texto_error))
                self.last_error_wall = self._wall()

        ts_frame = stats.get("last_frame_ts")
        try:
            ts_frame = float(ts_frame) if ts_frame else None
        except (TypeError, ValueError):
            ts_frame = None
        if ts_frame and ts_frame > 0:
            self.frame_decoded(total=frames, ts_capture=ts_frame)
        elif frames:
            self.frame_decoded(total=frames)

    def set_state(self, state: str) -> None:
        with self._lock:
            self.state = str(state)

    # -- lectura ---------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            conectado = 0.0
            if self.connected_since:
                conectado = max(0.0, now - self.connected_since)
            total_conectado = self.connected_total_s + conectado
            edad = None
            if self.last_frame_wall:
                edad = round(max(0.0, self._wall() - self.last_frame_wall), 3)
            return {
                "backend": self.backend,
                "state": self.state,
                "transport": self.transport,
                "profile": self.profile,
                "decoder_threads": self.decoder_threads,
                "width": self.width,
                "height": self.height,
                "source_fps": self.source_fps,
                "codec": self.codec,
                "connected_now_s": round(conectado, 3),
                "connected_total_s": round(total_conectado, 3),
                "time_to_first_frame_s": self.time_to_first_frame_s,
                "frame_age_s": edad,
                "capture_lag_s": self.capture_lag_s,
                "frame_age_p50_s": self._age_p.percentile(0.50),
                "frame_age_p95_s": self._age_p.percentile(0.95),
                "lag_p50_s": self._lag_p.percentile(0.50),
                "lag_p95_s": self._lag_p.percentile(0.95),
                "decoded_total": self.frames_decoded,
                "delivered_total": self.frames_delivered,
                "replaced_total": self.frames_replaced,
                "read_failures": self.read_failures,
                "decode_errors": self.decode_errors,
                "reconnect_count": self.reconnect_count,
                "reconnect_reasons": dict(sorted(self.reconnect_reasons.items())),
                "errors_by_category": dict(sorted(self.errors_by_category.items())),
                "open_attempts": self.open_attempts,
                "open_failures": self.open_failures,
                "successful_opens": self.successful_opens,
                "child_restart_count": self.child_restart_count,
                "child_exit_count": self.child_exit_count,
                "format_changes": self.format_changes,
                "stderr_suppressed": self.stderr_suppressed,
                "last_error": self.last_error,
                "last_error_category": self.last_error_category,
                "last_error_age_s": (round(self._wall() - self.last_error_wall, 1)
                                     if self.last_error_wall else None),
                **{f"decoded_fps_{int(w)}s": self._decoded_rate[w].rate(now)
                   for w in self.windows},
                **{f"delivered_fps_{int(w)}s": self._delivered_rate[w].rate(now)
                   for w in self.windows},
            }
