"""Worker de una cámara para el pipeline de stream.

Una sola lectura RTSP por cámara. Mantiene el búfer circular en RAM, evalúa
movimiento, abre/cierra eventos y propone candidatos al selector. **No** carga
modelos de reconocimiento ni escribe MP4.

Las dependencias pesadas (captura RTSP, redimensionado, JPEG) se inyectan o se
importan de forma perezosa, de modo que la lógica sea testeable sin cámara.
"""
from __future__ import annotations

import collections
import dataclasses
import os
import re
import time
from typing import Callable

from motor.core.candidate_selector import CandidateSelector
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer

_RTSP_URL_RE = re.compile(r"(?:rtsp|https?)://\S+", re.IGNORECASE)


def sanitize_error(exc: BaseException, url: str | None = None) -> str:
    """Texto corto de error sin URL ni credenciales RTSP.

    `cv2` suele incluir la URL completa (con usuario:contraseña) en el mensaje
    de error; esa cadena nunca debe acabar en logs ni en el estado público.
    """
    msg = str(exc or "").strip()
    prefix = type(exc).__name__
    text = f"{prefix}: {msg}" if msg else prefix
    if url:
        text = text.replace(url, "<url>")
    text = _RTSP_URL_RE.sub("<url>", text)
    return " ".join(text.split())[:200]


def _ffmpeg_opener(url: str, open_timeout_ms: int, read_timeout_ms: int):
    """Abre RTSP con timeouts reales de apertura y lectura (backend FFMPEG).

    Sin estos parámetros `cv2.VideoCapture(url)` puede quedarse bloqueado
    indefinidamente en `open()` o `read()` (incidente de captura congelada).
    """
    import cv2

    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(open_timeout_ms),
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(read_timeout_ms),
    ])


def _default_resize(scale: float) -> Callable:
    def fn(frame):
        import cv2

        if scale == 1.0:
            return frame
        return cv2.resize(frame, None, fx=scale, fy=scale)

    return fn


def _default_encoder(quality: int = 80) -> Callable:
    def fn(frame) -> bytes:
        import cv2

        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            raise RuntimeError("no se pudo codificar el fotograma a JPEG")
        return buf.tobytes()

    return fn


class CameraWorker:
    """Lector y planificador de una cámara."""

    def __init__(
        self,
        *,
        local_id: int,
        camera_id: str,
        url: str | None = None,
        buffer: StreamRingBuffer,
        selector: CandidateSelector,
        on_candidate: Callable[[FrameCandidate], None],
        on_event_closed: Callable[[dict], None],
        motion_detector,
        encoder: Callable | None = None,
        candidate_jpeg_quality: int = 0,
        resize: Callable | None = None,
        quality_fn: Callable | None = None,
        clock: Callable[[], float] = time.time,
        event_end_grace_s: float = 1.5,
        max_event_s: float = 180.0,
        crossing_tracker=None,
        on_crossing: Callable | None = None,
        resize_scale: float = 0.5,
        fps: int = 12,
        open_timeout_ms: int = 5000,
        read_timeout_ms: int = 5000,
        reconnect_backoff_s: float = 1.0,
        reconnect_backoff_max_s: float = 30.0,
        reconnect_attempts: int = 5,
        buffer_fps: float = 2.0,
        capture_factory: Callable | None = None,
        early_motion_trigger: bool = True,
        presupuesto_ok: Callable | None = None,
        governor=None,
        fallback_url: str | None = None,
        motion_rescale_ref: tuple[int, int] | None = None,
        on_stream_resolved: Callable | None = None,
    ):
        self.local_id = int(local_id)
        self.camera_id = str(camera_id)
        self.url = url
        # V4.2/Q03: degradación por fuente. Si el substream forzado no se puede
        # abrir/entregar en un tiempo acotado, se vuelve a la URL original
        # (único stream) y se registra el motivo. Sin listas de cámaras.
        self.fallback_url = str(fallback_url or "")
        # V4.2/Q03: preservar el área mínima efectiva (dontCare) al cambiar de
        # main a substream: el detector de movimiento trabaja sobre el frame
        # redimensionado y el área en px² debe escalar con la resolución.
        self._motion_rescale_ref = (
            (int(motion_rescale_ref[0]), int(motion_rescale_ref[1]))
            if motion_rescale_ref else None)
        self._motion_rescaled = self._motion_rescale_ref is None
        self.fallback_active = False
        self._fallback_checked = not bool(self.fallback_url)
        self.stream_motion_note = ""
        # V4.3/T05: resultado de la escalera de substream resuelto en captura.
        self.stream_effective: dict = {}
        self.hq_url: str | None = None
        self._resolved_id = None
        self.on_stream_resolved = on_stream_resolved
        try:
            self.substream_fallback_s = max(
                1.0, float(os.environ.get("RF_SUBSTREAM_FALLBACK_S") or 15.0))
        except (TypeError, ValueError):
            self.substream_fallback_s = 15.0
        try:
            self.substream_max_width = max(
                320.0, float(os.environ.get("RF_SUBSTREAM_MAX_WIDTH") or 1280.0))
        except (TypeError, ValueError):
            self.substream_max_width = 1280.0
        self.buffer = buffer
        self.selector = selector
        self.on_candidate = on_candidate
        self.on_event_closed = on_event_closed
        self.motion = motion_detector
        # Detección de cruces sobre el mismo fotograma reducido que usa el
        # movimiento. `on_crossing(events, frame_original, ts)` persiste/marca.
        self.crossing_tracker = crossing_tracker
        self.on_crossing = on_crossing
        self.crossings = 0
        self.last_crossing_error = ""
        self.encoder = encoder or _default_encoder()
        # spec 50: los candidatos se codifican a mayor calidad que el búfer.
        # Antes ambos usaban calidad 80 y el worker volvía a decodificar el
        # JPEG: doble compresión antes de medir nitidez/embedding.
        self.candidate_encoder = (
            _default_encoder(int(candidate_jpeg_quality))
            if int(candidate_jpeg_quality or 0) > 0 else None)
        self.resize = resize or _default_resize(resize_scale)
        self.quality_fn = quality_fn or (lambda frame: 0.0)
        self.clock = clock
        self.event_end_grace_s = float(event_end_grace_s)
        # Con movimiento continuo el evento podría no cerrarse nunca: sus cubos
        # y su lista de candidatos crecerían sin límite (fuga de memoria) y el
        # selector iría emitiendo indefinidamente. Se corta por duración y, si
        # sigue habiendo movimiento, se abre un evento nuevo en el acto.
        self.max_event_s = float(max_event_s)
        self._event_started_ts = 0.0
        self.fps = max(1, int(fps))
        self.open_timeout_ms = max(1, int(open_timeout_ms))
        self.read_timeout_ms = max(1, int(read_timeout_ms))
        self.reconnect_backoff_s = max(0.0, float(reconnect_backoff_s))
        self.reconnect_backoff_max_s = max(
            self.reconnect_backoff_s, float(reconnect_backoff_max_s))
        # Obsoleto: se conserva por compatibilidad con llamadas antiguas, pero
        # ya NO limita los reintentos (la reconexión es infinita con backoff).
        self.reconnect_attempts = max(1, int(reconnect_attempts))
        # Ritmo de codificación JPEG de fotogramas NO candidatos (los que solo
        # sirven al búfer/clip). Codificar todos los frames con movimiento a
        # 10 fps x 11 cámaras costaba varios núcleos: medido 2026-12-07. Los
        # fotogramas que sí son candidatos se codifican SIEMPRE (a su calidad).
        self.buffer_fps = max(0.0, float(buffer_fps or 0.0))
        # V4.2/Q03.5: un fotograma con error de decodificación, o los inmediatos
        # tras una reconexión, no alimentan el detector de movimiento hasta
        # agotar el periodo de estabilización (keyframe/recuperación).
        try:
            self.motion_stabilize_s = max(
                0.0, float(os.environ.get("RF_MOTION_STABILIZE_S") or 2.0))
        except (TypeError, ValueError):
            self.motion_stabilize_s = 2.0
        self._motion_suppress_until = 0.0
        self.motion_suppressed_frames = 0
        self._cap_last_decode_errors = 0
        self._cap_last_reconnects = 0
        # Captura: abrir el evento en el PRIMER fotograma con movimiento, sin
        # esperar a que la ventana de `porcentaje_mov` se llene. En cámaras
        # altas/lejanas (hotel) el umbral antiguo exigía ~4,5 s continuos y
        # los pases cortos desaparecían antes de llegar al detector facial.
        self.early_motion_trigger = bool(early_motion_trigger)
        # V4.2/Q04: persistencia mínima global para el disparo temprano por un
        # solo fotograma con motion==1 (un pico aislado de ruido no abre
        # evento). 1 = comportamiento histórico.
        try:
            self.motion_early_min_frames = max(
                1, int(os.environ.get("RF_MOTION_EARLY_MIN_FRAMES") or 1))
        except (TypeError, ValueError):
            self.motion_early_min_frames = 1
        self._motion_racha = 0
        self.candidates_emitidos = 0
        self._roi_area_sum = 0.0
        self._roi_n = 0
        self._last_enc_ts = 0.0
        # V4/S10: medición real de trabajo: una sola codificación por
        # fotograma candidato (antes se codificaba a q80 para el búfer y se
        # recodificaba a q94 para el candidato).
        self.jpeg_encodes = 0
        self.quality_calls = 0
        self.quality_errors = 0

        # V3/F6: disparo adaptativo (regiones/zonas/acumulación/iluminación/
        # ruido), FPS de análisis adaptativos y muestreo de seguridad. Flags
        # OFF por defecto: sin ellos el worker se comporta exactamente igual.
        # Cada mecanismo es independiente: RF_MOTION_ADAPTIVE (detector),
        # RF_ADAPTIVE_FPS (cadencia de análisis) y RF_MOTION_SEGURIDAD_S
        # (comprobación periódica independiente del movimiento).
        self.motion_adaptive = None
        self.adaptive_fps = None
        self._fps_adaptativo_on = False
        self.seguridad_interval_s = 0.0
        self.presupuesto_ok = presupuesto_ok
        self.governor = governor
        self.seguridad_eventos = 0
        self.seguridad_candidatos = 0
        self.fps_omitidos = 0
        self._incipiente = False
        self._evento_por_seguridad = False
        # V4/S11: desencadenante exclusivo por evento (normal, debil_persistente,
        # seguridad, cruce, alarma o mixto) y contadores agregados para medir
        # cada mecanismo sin confundirlos con los contadores históricos V3.
        self._event_triggers: set[str] = set()
        self.event_trigger_counts: dict[str, int] = {}
        try:
            from motor.core.stream_sampling import (
                AdaptiveFpsController, AdaptiveFpsPolicy,
                adaptive_fps_enabled, seguridad_interval_s)
            self._fps_adaptativo_on = bool(adaptive_fps_enabled())
            self.seguridad_interval_s = seguridad_interval_s()
            if self._fps_adaptativo_on or self.seguridad_interval_s > 0:
                self.adaptive_fps = AdaptiveFpsController(
                    AdaptiveFpsPolicy.desde_entorno(),
                    fps_max=float(self.fps))
        except Exception:  # noqa: BLE001 — nunca impedir la captura
            self._fps_adaptativo_on = False
            self.seguridad_interval_s = 0.0
            self.adaptive_fps = None
        try:
            from motor.core.stream_sampling import (envolver,
                                                    motion_adaptive_enabled)
            if motion_adaptive_enabled():
                self.motion = envolver(motion_detector, camera_id=camera_id)
                if getattr(self.motion, "adaptativo", False):
                    self.motion_adaptive = self.motion
        except Exception:  # noqa: BLE001 — nunca impedir la captura
            self.motion_adaptive = None

        # Si se inyecta, `run()` usa un capturador con hilo propio
        # (LatestFrameCapture) en lugar del bucle síncrono `cap.read()`.
        # Firma esperada: capture_factory(url, open_ms, read_ms) -> capturador
        # con read_latest()/stop() y contadores reconnects/dropped/last_error.
        self.capture_factory = capture_factory

        # Métricas públicas para la salud/frescura del stream.
        self.reconnects = 0
        self.last_error = ""
        self.last_frame_ts = 0.0
        # Métricas de captura (sólo con capture_factory):
        #   capture_dropped: frames que el capturador dejó atrás (retraso).
        #   capture_lag_s: retraso del último frame entregado respecto a su captura.
        self.capture_dropped = 0
        self.capture_lag_s = 0.0
        self.capture = None
        self.last_frame = None
        # Snapshot completo de métricas del capturador (tasas, motivos de
        # reconexión, percentiles, tiempos...). Lo expone el runner en status().
        self.capture_stats: dict = {}

        self.frame_idx = 0
        self.frames = 0
        # Muestras (monotónico, frames) para el FPS PROCESADO por ventana. Las
        # tasas decodificadas las da el capturador; éstas miden lo que el
        # worker llegó a procesar (movimiento/cruces/selector).
        self._proc_samples: collections.deque[tuple[float, int]] = collections.deque()
        self.events = 0
        self.last_motion_ts = 0.0
        self.event_open = False
        self.event_id: str | None = None
        self._keep_evidence = False
        self._reasons: set[str] = set()
        self._event_candidates: list[FrameCandidate] = []

    # -- marcas externas (cara, cruce, alarma) -------------------------

    def mark_face_found(self) -> None:
        self._keep_evidence = True
        self._reasons.add("face")
        self.selector.mark_face_found()

    def mark_crossing(self) -> None:
        self._keep_evidence = True
        self._reasons.add("crossing")
        self._event_triggers.add("cruce")

    def mark_alarm(self) -> None:
        self._keep_evidence = True
        self._reasons.add("alarm")
        self._event_triggers.add("alarma")

    def _motivo_movimiento(self) -> str:
        """Clasifica el disparo de movimiento actual (normal vs débil)."""
        motivo = str(getattr(self.motion, "ultimo_motivo", "") or "")
        if motivo in ("persistente", "acumulacion"):
            return "debil_persistente"
        return "normal"

    # -- procesamiento -------------------------------------------------

    def _sync_stream_resolved(self, capture) -> None:
        """Adopta la URL/efecto resueltos por la escalera del capturador (T05)."""
        fn = getattr(capture, "resolved_info", None)
        if not callable(fn):
            return
        try:
            info = fn()
        except Exception:  # noqa: BLE001
            return
        if not isinstance(info, dict):
            return
        rid = (info.get("label"), info.get("width"), info.get("height"),
               info.get("note"), info.get("main_width"))
        if rid == self._resolved_id:
            return
        self._resolved_id = rid
        a_url = info.get("analysis_url")
        if a_url:
            try:
                self.url = str(a_url)
            except Exception:  # noqa: BLE001
                pass
        self.hq_url = str(info.get("main_url") or "")
        label = str(info.get("label") or "")
        note = str(info.get("note") or "")
        if info.get("kind") == "main":
            self.fallback_url = ""
        if note:
            self.stream_motion_note = (
                f"{label}:{note}" if label else note)[:200]
        elif label and label != "principal":
            self.stream_motion_note = f"{label} ({info.get('width')}x{info.get('height')})"
        else:
            self.stream_motion_note = ""
        self.stream_effective = {
            "label": label, "kind": info.get("kind"),
            "profile": info.get("profile") or {},
            "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0),
            "note": note[:200],
            "main_label": info.get("main_label"),
            "main_width": info.get("main_width"),
            "main_height": info.get("main_height"),
            "main_verified": bool(info.get("main_verified")),
            "resolved_at": time.time(),
        }
        # La escalera ya revalida por fallos; no duplicar el fallback ciego.
        self._fallback_checked = True
        cb = getattr(self, "on_stream_resolved", None)
        if callable(cb):
            try:
                cb(self.camera_id, dict(self.stream_effective))
            except Exception:  # noqa: BLE001
                pass

    def _note_capture_health(self, stats_like, ts: float) -> None:
        """V4.2/Q03.5: activa la supresión de movimiento tras error/reconexión.

        ``stats_like`` puede ser el capturador o su dict de ``stats()``. Un
        aumento de ``decode_errors`` o ``reconnects`` (respecto a la última
        lectura) marca un periodo de estabilización: los fotogramas siguientes
        hasta su vencimiento no alimentan el detector de movimiento.
        """
        if float(getattr(self, "motion_stabilize_s", 0.0) or 0.0) <= 0:
            return
        try:
            stats = stats_like.stats() if hasattr(stats_like, "stats") else stats_like
        except Exception:  # noqa: BLE001
            stats = None
        if not isinstance(stats, dict):
            return
        try:
            decerr = int(stats.get("decode_errors") or 0)
            recon = int(stats.get("reconnects") or 0)
        except (TypeError, ValueError):
            return
        prev_errors = int(getattr(self, "_cap_last_decode_errors", 0))
        prev_recon = int(getattr(self, "_cap_last_reconnects", 0))
        if decerr > prev_errors or recon > prev_recon:
            self._motion_suppress_until = max(
                float(getattr(self, "_motion_suppress_until", 0.0) or 0.0),
                float(ts) + float(getattr(self, "motion_stabilize_s", 0.0)))
        # V4.10 (AC02/C): propagar la reconexión REAL al ciclo productivo
        # (fuente histórica JPEG) para que abra una nueva época y los
        # snapshots no mezclen paquetes de dos conexiones.
        if recon > prev_recon:
            _cb = getattr(self, "on_capture_reconnect", None)
            if callable(_cb):
                try:
                    _cb(int(recon - prev_recon))
                except Exception:  # noqa: BLE001 — nunca rompe la captura
                    pass
        self._cap_last_decode_errors = decerr
        self._cap_last_reconnects = recon

    def process_frame(self, frame, ts: float | None = None,
                      corrupt: bool = False,
                      motion_info: dict | None = None) -> list[FrameCandidate]:
        """Procesa un fotograma y devuelve los candidatos emitidos.

        Un fotograma marcado ``corrupt`` (error de decodificación) o dentro del
        periodo de estabilización tras un error/reconexión no alimenta el
        detector de movimiento (V4.2/Q03.5).

        V4.3/T04: si ``motion_info`` trae el resultado calculado en el proceso
        de captura (resize + movimiento allí), se usa directamente y no se
        vuelve a ejecutar el detector en este proceso.
        """
        ts = self.clock() if ts is None else float(ts)
        self.last_frame_ts = ts
        if frame is not None:
            self.last_frame = frame
            # V4.10 (D02): hook opcional para alimentar el búfer histórico HQ
            # de fuentes JPEG/MJPEG que reutiliza ESTA misma conexión.
            if not corrupt:
                _cb = getattr(self, "on_frame_raw", None)
                if callable(_cb):
                    try:
                        _cb(frame, ts)
                    except Exception:  # noqa: BLE001 — nunca rompe la captura
                        pass
        remote = motion_info if isinstance(motion_info, dict) else None
        if remote is not None and remote.get("suppressed"):
            self.frames += 1
            self.motion_suppressed_frames = int(
                getattr(self, "motion_suppressed_frames", 0)) + 1
            return []
        suppress_until = float(getattr(self, "_motion_suppress_until", 0.0) or 0.0)
        if remote is None and (corrupt or (suppress_until and ts <= suppress_until)):
            self.frames += 1
            self.motion_suppressed_frames = int(
                getattr(self, "motion_suppressed_frames", 0)) + 1
            return []
        # V3/F6: FPS de ANÁLISIS adaptativo (procesamiento, no adquisición).
        # En inactividad no se analiza movimiento/selector en cada fotograma;
        # el capturador sigue entregando el último fotograma fresco.
        adaptive = getattr(self, "adaptive_fps", None)
        if adaptive is not None and getattr(self, "_fps_adaptativo_on", False):
            if not adaptive.debe_procesar(ts, self._estado_adaptativo()):
                self.fps_omitidos = int(getattr(self, "fps_omitidos", 0)) + 1
                return []
        self.frames += 1
        ahora = time.monotonic()
        self._proc_samples.append((ahora, self.frames))
        while len(self._proc_samples) > 2 and self._proc_samples[0][0] < ahora - 120.0:
            self._proc_samples.popleft()

        motion_frame = None
        if remote is not None:
            # Movimiento calculado en el proceso hijo de captura (T04).
            motion = remote.get("motion")
            hay = bool(remote.get("hay"))
            self._motion_racha = int(remote.get("racha") or 0)
            self._incipiente = bool(remote.get("incipiente"))
            bbox_rem = remote.get("bbox")
            try:
                self.motion.incipiente = self._incipiente
                self.motion.last_bbox_norm = (
                    tuple(bbox_rem) if bbox_rem is not None else None)
                if hasattr(self.motion, "ultimo_motivo"):
                    self.motion.ultimo_motivo = str(remote.get("motivo") or "")
                if hasattr(self.motion, "ultimo_brusco"):
                    self.motion.ultimo_brusco = bool(remote.get("brusco"))
                if self.motion_adaptive is not None:
                    self.motion_adaptive.contadores = dict(
                        remote.get("contadores") or {})
                    self.motion_adaptive.ultimo_motivo = str(
                        remote.get("motivo") or "")
                    self.motion_adaptive.ultimo_brusco = bool(
                        remote.get("brusco"))
            except Exception:  # noqa: BLE001
                pass
            if self.crossing_tracker is not None:
                # Los cruces necesitan el fotograma reducido en este proceso.
                motion_frame = self.resize(frame)
        else:
            motion_frame = self.resize(frame)
        if remote is None:
            # (el bloque de reescalado de dontCare se aplica una sola vez)
            if not getattr(self, "_motion_rescaled", True):
                try:
                    ref_w, ref_h = self._motion_rescale_ref
                    mf_h, mf_w = motion_frame.shape[:2]
                    ratio = (float(mf_w) * float(mf_h)) / max(1.0, float(ref_w) * float(ref_h))
                    cfg = getattr(self.motion, "cfg", None)
                    base_cfg = getattr(getattr(self.motion, "base", None), "cfg", None)
                    for c in (cfg, base_cfg):
                        if c is not None and hasattr(c, "dontCare"):
                            c.dontCare = max(1, int(round(float(c.dontCare) * ratio)))
                    self._motion_rescaled = True
                except Exception:  # noqa: BLE001 — nunca romper el movimiento
                    self._motion_rescaled = True
            motion, hay = self.motion.process(motion_frame)
            if motion == 1:
                self._motion_racha = int(getattr(self, "_motion_racha", 0)) + 1
            elif motion is not None:
                self._motion_racha = 0
            self._incipiente = bool(getattr(self.motion, "incipiente", False))
        # Muestreo de seguridad (F6.4): comprobación periódica independiente del
        # movimiento, repartida en el tiempo entre cámaras (fase por camera_id)
        # y sujeta al presupuesto (F2) si se inyecta `presupuesto_ok`.
        seguridad = False
        intervalo_seg = float(getattr(self, "seguridad_interval_s", 0.0) or 0.0)
        if (intervalo_seg > 0 and adaptive is not None
                and not self.event_open and self._hay_presupuesto()):
            if adaptive.seguridad_due(self.camera_id, ts, intervalo_seg):
                seguridad = True
        if seguridad:
            self.seguridad_eventos = int(
                getattr(self, "seguridad_eventos", 0)) + 1
            self._reasons.add("seguridad")
            self._event_triggers.add("seguridad")
        # El JPEG solo hace falta para el búfer: fotograma del candidato y
        # evidencia del clip. Sin movimiento ni evento no se codifica nada. Con
        # movimiento/evento se codifica a `buffer_fps` (por defecto 2/s) y, si
        # el frame acaba siendo candidato, se recodifica a toda calidad justo
        # después (ver más abajo): así el coste de JPEG no compite con la
        # inferencia (a 10 fps x 11 cámaras eran varios núcleos).
        interes = bool(hay or self.event_open or seguridad)
        if interes and self.buffer_fps > 0:
            need_bg = (ts - self._last_enc_ts) >= (1.0 / self.buffer_fps)
        else:
            need_bg = False
        _orig_size = None
        try:
            _orig_size = (int(frame.shape[1]), int(frame.shape[0]))
        except Exception:  # noqa: BLE001
            _orig_size = None
        # V4/S10: no se codifica aquí el fotograma. Si acaba siendo candidato
        # se codifica UNA vez a calidad de candidato; si no, a calidad de
        # búfer. Antes un candidato se codificaba dos veces (80 y 94).
        jpeg_pendiente = None

        emitted: list[FrameCandidate] = []

        # Cruces de línea ANTES de abrir/cerrar el evento: si el cruce es el
        # primer indicio (el detector de movimiento puede ir por detrás), la
        # marca queda adherida al evento que se abre en este mismo fotograma.
        eventos_cruce = self._detect_crossings(motion_frame, frame, ts)
        if eventos_cruce:
            self.crossings += len(eventos_cruce)
            self.mark_crossing()
            if self.on_crossing is not None:
                try:
                    self.on_crossing(eventos_cruce, frame, ts)
                except Exception as exc:  # noqa: BLE001 — nunca romper la captura
                    self.last_crossing_error = str(exc)[:200]
            if not self.event_open:
                self._open_event(ts)

        # Disparo temprano: un fotograma con movimiento abre ya el evento.
        # `hay` (porcentaje sobre la ventana) se conserva para la histeresis y
        # para el cierre; no para retrasar la primera evidencia.
        early_ok = bool(
            self.early_motion_trigger and motion == 1
            and self._motion_racha >= max(1, int(getattr(
                self, "motion_early_min_frames", 1) or 1)))
        primera_evidencia = bool(hay or early_ok or seguridad)
        if primera_evidencia and not self.event_open:
            self._open_event(ts)
            # ¿El evento se abrió EXCLUSIVAMENTE por muestreo de seguridad?
            self._evento_por_seguridad = bool(
                seguridad and not (hay or eventos_cruce or early_ok))
        if self.event_open and motion == 1:
            # Solo se atribuye movimiento cuando de verdad abre o mantiene un
            # evento (con early_motion_trigger=False y hay=False no lo abre).
            self._event_triggers.add(self._motivo_movimiento())

        if (self.event_open and self.max_event_s > 0
                and (ts - self._event_started_ts) > self.max_event_s):
            # Evento demasiado largo: se cierra y, si sigue habiendo movimiento,
            # se abre uno nuevo para no perder la continuidad de la vigilancia.
            self._close_event(ts)
            if hay:
                self._event_triggers.add(
                    self._motivo_movimiento() if motion == 1 else "normal")
                self._open_event(ts)

        if self.event_open:
            if hay or (self.early_motion_trigger and motion == 1):
                self.last_motion_ts = ts
            # V4/S06/S10: análisis barato del fotograma solo si el selector
            # puede emitir; cualquier fallo de la medida no bloquea el primer
            # fotograma protegido (se degrada a calidad 0.0 y sigue).
            need_quality = True
            can_emit = getattr(self.selector, "would_need_quality", None)
            if callable(can_emit):
                try:
                    need_quality = bool(can_emit(ts))
                except Exception:  # noqa: BLE001 — ante duda, medir como siempre
                    need_quality = True
            quality = 0.0
            if need_quality:
                self.quality_calls = int(
                    getattr(self, "quality_calls", 0)) + 1
                try:
                    quality = float(self.quality_fn(frame))
                except Exception:  # noqa: BLE001 — nunca romper la captura
                    self.quality_errors = int(
                        getattr(self, "quality_errors", 0)) + 1
                    quality = 0.0
            candidate = self.selector.offer(
                self.frame_idx,
                ts,
                quality=quality,
                motion_ratio=float(motion or 0),
                keep_evidence=self._keep_evidence,
                reasons=tuple(sorted(self._reasons)),
            )
            if candidate is not None:
                # BBox de movimiento del frame actual (spec 34, F2): el detector
                # de caras lo usa para recortar a resolución nativa. No cambia
                # el candidato salvo ese campo opcional.
                roi = getattr(self.motion, "last_bbox_norm", None)
                if roi is not None:
                    candidate = dataclasses.replace(candidate, roi=tuple(roi))
                    try:
                        self._roi_area_sum = float(getattr(
                            self, "_roi_area_sum", 0.0)) + max(
                            0.0, (float(roi[2]) - float(roi[0]))
                            * (float(roi[3]) - float(roi[1])))
                        self._roi_n = int(getattr(self, "_roi_n", 0)) + 1
                    except (TypeError, ValueError, IndexError):
                        pass
                # Pistas corporales del detector de cruces: permiten asociar la
                # cara que se detecte en este fotograma al cuerpo que cruzó.
                if self.crossing_tracker is not None:
                    try:
                        tracks = self.crossing_tracker.active_tracks()
                    except Exception:  # noqa: BLE001 — nunca romper la captura
                        tracks = []
                    if tracks:
                        candidate = dataclasses.replace(
                            candidate, body_tracks=tuple(tracks))
                # V4/S10: UNA sola codificación, ya a calidad de candidato.
                self.jpeg_encodes = int(
                    getattr(self, "jpeg_encodes", 0)) + 1
                jpeg = (self.candidate_encoder or self.encoder)(frame)
                self.buffer.push(
                    self.frame_idx, ts, jpeg, quality=float(quality or 0.0),
                    motion_ratio=float(motion or 0),
                    original_size=_orig_size,
                )
                self._last_enc_ts = ts
                self.buffer.pin(candidate.frame_idx)
                self._event_candidates.append(candidate)
                self.candidates_emitidos = int(
                    getattr(self, "candidates_emitidos", 0)) + 1
                emitted.append(candidate)
                if ("seguridad" in self._reasons
                        and getattr(self, "_evento_por_seguridad", False)):
                    # F6.4: candidatos recuperados exclusivamente por el
                    # muestreo de seguridad (se registran aparte).
                    self.seguridad_candidatos = int(
                        getattr(self, "seguridad_candidatos", 0)) + 1
                self.on_candidate(candidate)
            elif need_bg:
                self.jpeg_encodes = int(
                    getattr(self, "jpeg_encodes", 0)) + 1
                jpeg_pendiente = self.encoder(frame)
                self.buffer.push(
                    self.frame_idx, ts, jpeg_pendiente, quality=0.0,
                    motion_ratio=float(motion or 0),
                    original_size=_orig_size,
                )
                self._last_enc_ts = ts
            else:
                self.buffer.push(
                    self.frame_idx, ts, b"", quality=0.0,
                    motion_ratio=float(motion or 0),
                    original_size=_orig_size,
                )

            if not hay and (ts - self.last_motion_ts) > self.event_end_grace_s:
                self._close_event(ts)
        else:
            if need_bg:
                self.jpeg_encodes = int(
                    getattr(self, "jpeg_encodes", 0)) + 1
                jpeg_pendiente = self.encoder(frame)
                self.buffer.push(
                    self.frame_idx, ts, jpeg_pendiente, quality=0.0,
                    motion_ratio=float(motion or 0),
                    original_size=_orig_size,
                )
                self._last_enc_ts = ts
            else:
                self.buffer.push(
                    self.frame_idx, ts, b"", quality=0.0,
                    motion_ratio=float(motion or 0),
                    original_size=_orig_size,
                )

        self.frame_idx += 1
        return emitted

    def _estado_adaptativo(self) -> str:
        """Estado para la tabla de FPS de análisis adaptativos (F6.3)."""
        if self.event_open:
            face = False
            try:
                face = bool(getattr(self.selector, "face_found", False))
            except Exception:  # noqa: BLE001
                face = False
            if face or "face" in self._reasons:
                return "rostro_ok"
            if ("cruce" in self._reasons or "crossing" in self._reasons
                    or "alarm" in self._reasons or "alarma" in self._reasons):
                return "evento"
            return "evento_sin_rostro"
        if self._incipiente:
            return "incipiente"
        return "inactividad"

    def _hay_presupuesto(self) -> bool:
        """Presupuesto disponible para el muestreo de seguridad (F2).

        Orden: hook `presupuesto_ok()` inyectado (tests/runner) > `governor`
        con `permite_prioridad(4)` (primera recuperación de persona sin rostro)
        > sin restricción cuando no hay integración disponible.
        """
        fn = getattr(self, "presupuesto_ok", None)
        if fn is not None:
            try:
                return bool(fn())
            except Exception:  # noqa: BLE001 — ante duda, no gastar
                return False
        gov = getattr(self, "governor", None)
        if gov is not None:
            try:
                permite = getattr(gov, "permite_prioridad", None)
                if callable(permite):
                    return bool(permite(4))
                return bool(getattr(gov, "permite_prioridad", True))
            except Exception:  # noqa: BLE001 — ante duda, no gastar
                return False
        return True

    def adaptive_stats(self) -> dict:
        """Estado agregado de los mecanismos F6/S11 por cámara."""
        motion_adaptive = getattr(self, "motion_adaptive", None)
        fps = getattr(self, "adaptive_fps", None)
        fps_stats = {}
        if fps is not None and hasattr(fps, "stats"):
            try:
                fps_stats = dict(fps.stats() or {})
            except Exception:  # noqa: BLE001
                fps_stats = {}
        return {
            "motion_adaptive": bool(motion_adaptive is not None),
            "adaptive_fps": bool(getattr(self, "_fps_adaptativo_on", False)),
            "fps_omitidos": int(getattr(self, "fps_omitidos", 0)),
            "seguridad_interval_s": float(
                getattr(self, "seguridad_interval_s", 0.0) or 0.0),
            "seguridad_eventos": int(getattr(self, "seguridad_eventos", 0)),
            "seguridad_candidatos": int(
                getattr(self, "seguridad_candidatos", 0)),
            "trigger_counts": dict(getattr(self, "event_trigger_counts", {})),
            "motion_contadores": dict(
                getattr(motion_adaptive, "contadores", {}) or {}),
            "motion_ultimo_motivo": str(
                getattr(motion_adaptive, "ultimo_motivo", "") or ""),
            "motion_ultimo_brusco": bool(
                getattr(motion_adaptive, "ultimo_brusco", False)),
            "fps": fps_stats,
            "candidates_emitidos": int(
                getattr(self, "candidates_emitidos", 0)),
            "motion_racha": int(getattr(self, "_motion_racha", 0)),
            "roi_area_media": (
                round(float(getattr(self, "_roi_area_sum", 0.0))
                      / max(1, int(getattr(self, "_roi_n", 0))), 4)
                if getattr(self, "_roi_n", 0) else None),
        }

    def processed_fps(self, window_s: float = 60.0) -> float | None:
        """Frames procesados por segundo en la ventana (incluye cola ociosa).

        Se itera una COPIA: el hilo de captura añade muestras a la vez y
        `deque mutated during iteration` abortaba el ciclo de estado (el runner
        dejaba de escribir `stream_status.json` y de evaluar la salud).
        """
        muestras = list(self._proc_samples)
        if len(muestras) < 2:
            return None
        ahora = time.monotonic()
        inicio = ahora - max(1.0, float(window_s))
        base = muestras[0]
        for muestra in muestras:
            if muestra[0] <= inicio:
                base = muestra
            else:
                break
        dt = ahora - base[0]
        if dt <= 0:
            return None
        return round((self.frames - base[1]) / dt, 2)

    def _detect_crossings(self, motion_frame, frame, ts: float) -> list:
        """Ejecuta el tracker de cruces sobre el fotograma reducido.

        Devuelve los eventos del instante. Cualquier fallo del detector se
        registra y se ignora: la captura y la inferencia tienen prioridad.
        """
        if self.crossing_tracker is None:
            return []
        shape = getattr(frame, "shape", None)
        original_size = (int(shape[1]), int(shape[0])) if shape else None
        try:
            try:
                return self.crossing_tracker.process(
                    motion_frame, ts, original_size=original_size,
                    original_frame=frame) or []
            except TypeError:
                # Trackers antiguos (tests/fakes) sin `original_frame`.
                return self.crossing_tracker.process(
                    motion_frame, ts, original_size=original_size) or []
        except Exception as exc:  # noqa: BLE001
            self.last_crossing_error = str(exc)[:200]
            return []

    def _open_event(self, ts: float) -> None:
        self.events += 1
        self.event_open = True
        self.event_id = f"{self.camera_id}-{int(ts * 1000)}"
        self.last_motion_ts = ts
        self._event_started_ts = ts
        self._event_candidates = []
        self._evento_por_seguridad = False
        # Las marcas (cara/cruce/alarma) NO se reinician al abrir: un cruce o
        # una alarma pueden haberse detectado justo antes del primer frame.
        self.selector.begin_event(self.event_id, self.local_id, self.camera_id, ts)

    def _close_event(self, ts: float) -> None:
        candidates = self.selector.end_event(ts) or list(self._event_candidates)
        triggers = tuple(sorted(self._event_triggers))
        if len(triggers) == 1:
            trigger = triggers[0]
        elif triggers:
            trigger = "mixto"
        else:
            trigger = "desconocido"
        event = {
            "event_id": self.event_id,
            "local_id": self.local_id,
            "camera_id": self.camera_id,
            "started_at": candidates[0].frame_ts if candidates else ts,
            "ended_at": ts,
            "keep_evidence": bool(self._keep_evidence),
            "reasons": tuple(sorted(self._reasons)),
            "trigger": trigger,
            "triggers": triggers,
            "candidates": candidates,
        }
        counts = self.event_trigger_counts
        counts[trigger] = int(counts.get(trigger, 0)) + 1
        self.event_open = False
        self.event_id = None
        self._event_candidates = []
        self._keep_evidence = False
        self._reasons = set()
        self._event_triggers = set()
        self._evento_por_seguridad = False
        self.on_event_closed(event)

    def release_candidate(self, candidate: FrameCandidate) -> None:
        """Suelta la reserva del fotograma (ya persistido o descartado)."""
        self.buffer.unpin(candidate.frame_idx)

    # -- bucle real ----------------------------------------------------

    def _sleep_backoff(self, stop: Callable[[], bool] | None, seconds: float) -> bool:
        """Duerme de forma interrumpible. Devuelve True si se pidió parar.

        Se duerme en tramos cortos para que `stop()` corte el backoff (hasta
        30 s) sin esperar a que termine la ventana completa.
        """
        if seconds <= 0:
            return bool(stop()) if stop is not None else False
        deadline = time.monotonic() + seconds
        while True:
            if stop is not None and stop():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, remaining))

    def _sync_capture(self, capture) -> None:
        """Copia los contadores del capturador a las métricas del worker."""
        self.capture = capture
        self.reconnects = int(getattr(capture, "reconnects", self.reconnects))
        ce = getattr(capture, "last_error", "")
        if ce:
            self.last_error = ce
        elif int(getattr(capture, "frames_read", 0) or 0) > 0:
            # Captura sana: se olvida el error anterior (igual que el bucle legacy).
            self.last_error = ""
        self.capture_dropped = int(getattr(capture, "dropped", 0))
        lfts = float(getattr(capture, "last_frame_ts", 0.0) or 0.0)
        if lfts > self.last_frame_ts:
            self.last_frame_ts = lfts
        try:
            stats = capture.stats()
        except Exception:  # noqa: BLE001 — el estado nunca rompe la captura
            stats = None
        if isinstance(stats, dict):
            self.capture_stats = stats

    def _run_with_capture(self, capture_factory: Callable,
                          max_frames: int | None,
                          stop: Callable[[], bool] | None) -> int:
        """Bucle de consumo del capturador de última-foto (con hilo propio).

        El capturador lee tan rápido como llega el stream y descarta los frames
        intermedios; aquí sólo se decodifica/procesa el último disponible, con el
        tope de fps del worker. `frame_ts` es el instante REAL de captura.
        """
        if not self.url:
            raise RuntimeError("CameraWorker.run requiere una fuente RTSP (url)")
        capture = capture_factory(self.url, self.open_timeout_ms, self.read_timeout_ms)
        processed = 0
        intervalo = 1.0 / self.fps
        ultimo = 0.0
        stopped = False
        inicio_captura = self.clock()
        try:
            while True:
                if stop is not None and stop():
                    stopped = True
                    break
                # Fallback por fuente si el substream no entrega o no reduce
                # resolución (Q03; regla genérica, sin listas de cámaras).
                if (self.fallback_url and not self.fallback_active
                        and not getattr(self, "_fallback_checked", False)):
                    try:
                        st_cap = capture.stats() if hasattr(capture, "stats") else {}
                    except Exception:  # noqa: BLE001
                        st_cap = {}
                    frames_cap = int((st_cap or {}).get("frames_read") or 0)
                    open_fail = int((st_cap or {}).get("open_failures") or 0)
                    width_cap = int((st_cap or {}).get("width") or 0)
                    motivo = ""
                    elapsed_cap = self.clock() - inicio_captura
                    if frames_cap <= 0 and elapsed_cap >= self.substream_fallback_s:
                        motivo = ("substream_no_utilizable_fallback_main"
                                  + (f" (open_failures={open_fail})"
                                     if open_fail else ""))
                    elif frames_cap > 0 and width_cap >= int(
                            getattr(self, "substream_max_width", 1280)):
                        motivo = (f"substream_sin_reduccion_fallback_main"
                                  f" (width={width_cap})")
                    elif frames_cap > 0:
                        self._fallback_checked = True
                    if motivo:
                        self.fallback_active = True
                        self._fallback_checked = True
                        self.stream_motion_note = motivo
                        try:
                            capture.stop()
                        except Exception:  # noqa: BLE001
                            pass
                        self._sync_capture(capture)
                        self.url = self.fallback_url
                        capture = capture_factory(
                            self.url, self.open_timeout_ms, self.read_timeout_ms)
                        self._sync_capture(capture)
                        inicio_captura = self.clock()
                        continue

                # Tope de fps de proceso ANTES de leer: así se procesa el frame
                # más fresco posible (el capturador sigue quedándose con el
                # último mientras dormimos) y no se arrastra retraso.
                if ultimo:
                    espera = intervalo - (self.clock() - ultimo)
                    if espera > 0 and self._sleep_backoff(stop, espera):
                        stopped = True
                        break

                ok, frame, ts, _dropped = capture.read_latest(timeout=0.5)
                self._sync_capture(capture)
                if not ok:
                    continue

                ultimo = self.clock()
                # V4.2/Q03.5: errores de decodificación/reconexión recientes
                # suprimen la alimentación del detector de movimiento.
                self._note_capture_health(capture, ts)
                # Retraso real captura->proceso (debe ser ~0 sin acumulación).
                self.capture_lag_s = round(max(0.0, self.clock() - ts), 3)
                self._sync_stream_resolved(capture)
                meta = None
                take = getattr(capture, "take_frame_meta", None)
                if callable(take):
                    try:
                        meta = take()
                    except Exception:  # noqa: BLE001
                        meta = None
                self.process_frame(frame, ts=ts, motion_info=meta)
                processed += 1
                if max_frames is not None and processed >= max_frames:
                    break
        finally:
            capture.stop()
            self._sync_capture(capture)

        if stopped:
            return processed
        if max_frames is not None and processed >= max_frames:
            self.last_error = self.last_error or "límite de fotogramas alcanzado"
        elif not self.last_error:
            self.last_error = "lector detenido"
        return processed

    def run(self, *, max_frames: int | None = None, stop: Callable[[], bool] | None = None,
            open_capture: Callable | None = None,
            capture_factory: Callable | None = None) -> int:
        """Bucle de lectura RTSP. Devuelve los fotogramas procesados.

        Reconexión INFINITA con backoff exponencial. `open_capture`, si se
        inyecta, recibe `(url, open_timeout_ms, read_timeout_ms)` y se usa en el
        bucle síncrono legacy. Si hay `capture_factory` (en el constructor o en
        esta llamada), se usa el capturador de última-foto con hilo propio.
        """
        factory = capture_factory or self.capture_factory
        if factory is not None:
            return self._run_with_capture(factory, max_frames, stop)
        if not self.url:
            raise RuntimeError("CameraWorker.run requiere una fuente RTSP (url)")
        opener = open_capture or _ffmpeg_opener
        processed = 0
        intervalo = 1.0 / self.fps
        ultimo = 0.0
        backoff = self.reconnect_backoff_s
        cap = None
        stopped = False
        try:
            while True:
                if stop is not None and stop():
                    stopped = True
                    break

                if cap is None:
                    try:
                        cap = opener(self.url, self.open_timeout_ms, self.read_timeout_ms)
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
                        cap = None
                        if self._sleep_backoff(stop, backoff):
                            stopped = True
                            break
                        backoff = min(max(backoff * 2.0, self.reconnect_backoff_s),
                                      self.reconnect_backoff_max_s)
                        continue

                try:
                    ok, frame = cap.read()
                except Exception as exc:  # noqa: BLE001
                    ok, frame = False, None
                    self.last_error = sanitize_error(exc, self.url)

                if not ok or frame is None:
                    if not self.last_error:
                        self.last_error = "lectura RTSP vacía"
                    self.reconnects += 1
                    try:
                        cap.release()
                    except Exception:  # noqa: BLE001
                        pass
                    cap = None
                    if self._sleep_backoff(stop, backoff):
                        stopped = True
                        break
                    backoff = min(max(backoff * 2.0, self.reconnect_backoff_s),
                                  self.reconnect_backoff_max_s)
                    continue

                # Fotograma bueno: se resetea el backoff y la frescura.
                backoff = self.reconnect_backoff_s
                self.last_error = ""
                now = time.time()
                espera = intervalo - (now - ultimo)
                if espera > 0 and self._sleep_backoff(stop, espera):
                    stopped = True
                    break
                ultimo = time.time()
                self._note_capture_health(cap, time.time())
                self.process_frame(frame)
                processed += 1
                if max_frames is not None and processed >= max_frames:
                    break
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:  # noqa: BLE001
                    pass

        if stopped:
            return processed
        # Cualquier salida que no sea una parada explícita debe dejar motivo
        # para que la salud no considere el lector vivo.
        if max_frames is not None and processed >= max_frames:
            self.last_error = self.last_error or "límite de fotogramas alcanzado"
        elif not self.last_error:
            self.last_error = "lector detenido"
        return processed
