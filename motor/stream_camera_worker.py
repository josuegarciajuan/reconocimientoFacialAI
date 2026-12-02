"""Worker de una cámara para el pipeline de stream.

Una sola lectura RTSP por cámara. Mantiene el búfer circular en RAM, evalúa
movimiento, abre/cierra eventos y propone candidatos al selector. **No** carga
modelos de reconocimiento ni escribe MP4.

Las dependencias pesadas (captura RTSP, redimensionado, JPEG) se inyectan o se
importan de forma perezosa, de modo que la lógica sea testeable sin cámara.
"""
from __future__ import annotations

import time
from typing import Callable

from motor.core.candidate_selector import CandidateSelector
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer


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
        resize: Callable | None = None,
        quality_fn: Callable | None = None,
        clock: Callable[[], float] = time.time,
        event_end_grace_s: float = 1.5,
        max_event_s: float = 180.0,
        resize_scale: float = 0.5,
        fps: int = 12,
        reconnect_attempts: int = 5,
    ):
        self.local_id = int(local_id)
        self.camera_id = str(camera_id)
        self.url = url
        self.buffer = buffer
        self.selector = selector
        self.on_candidate = on_candidate
        self.on_event_closed = on_event_closed
        self.motion = motion_detector
        self.encoder = encoder or _default_encoder()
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
        self.reconnect_attempts = max(1, int(reconnect_attempts))

        self.frame_idx = 0
        self.frames = 0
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

    def mark_alarm(self) -> None:
        self._keep_evidence = True
        self._reasons.add("alarm")

    # -- procesamiento -------------------------------------------------

    def process_frame(self, frame, ts: float | None = None) -> list[FrameCandidate]:
        """Procesa un fotograma y devuelve los candidatos emitidos."""
        ts = self.clock() if ts is None else float(ts)
        self.frames += 1

        motion_frame = self.resize(frame)
        motion, hay = self.motion.process(motion_frame)
        jpeg = self.encoder(frame)
        self.buffer.push(
            self.frame_idx,
            ts,
            jpeg,
            quality=0.0,
            motion_ratio=float(motion or 0),
        )

        emitted: list[FrameCandidate] = []

        if hay and not self.event_open:
            self._open_event(ts)

        if (self.event_open and self.max_event_s > 0
                and (ts - self._event_started_ts) > self.max_event_s):
            # Evento demasiado largo: se cierra y, si sigue habiendo movimiento,
            # se abre uno nuevo para no perder la continuidad de la vigilancia.
            self._close_event(ts)
            if hay:
                self._open_event(ts)

        if self.event_open:
            if hay:
                self.last_motion_ts = ts
            candidate = self.selector.offer(
                self.frame_idx,
                ts,
                quality=float(self.quality_fn(frame)),
                motion_ratio=float(motion or 0),
                keep_evidence=self._keep_evidence,
                reasons=tuple(sorted(self._reasons)),
            )
            if candidate is not None:
                self.buffer.pin(candidate.frame_idx)
                self._event_candidates.append(candidate)
                emitted.append(candidate)
                self.on_candidate(candidate)

            if not hay and (ts - self.last_motion_ts) > self.event_end_grace_s:
                self._close_event(ts)

        self.frame_idx += 1
        return emitted

    def _open_event(self, ts: float) -> None:
        self.events += 1
        self.event_open = True
        self.event_id = f"{self.camera_id}-{int(ts * 1000)}"
        self.last_motion_ts = ts
        self._event_started_ts = ts
        self._event_candidates = []
        # Las marcas (cara/cruce/alarma) NO se reinician al abrir: un cruce o
        # una alarma pueden haberse detectado justo antes del primer frame.
        self.selector.begin_event(self.event_id, self.local_id, self.camera_id, ts)

    def _close_event(self, ts: float) -> None:
        candidates = self.selector.end_event(ts) or list(self._event_candidates)
        event = {
            "event_id": self.event_id,
            "local_id": self.local_id,
            "camera_id": self.camera_id,
            "started_at": candidates[0].frame_ts if candidates else ts,
            "ended_at": ts,
            "keep_evidence": bool(self._keep_evidence),
            "reasons": tuple(sorted(self._reasons)),
            "candidates": candidates,
        }
        self.event_open = False
        self.event_id = None
        self._event_candidates = []
        self._keep_evidence = False
        self._reasons = set()
        self.on_event_closed(event)

    def release_candidate(self, candidate: FrameCandidate) -> None:
        """Suelta la reserva del fotograma (ya persistido o descartado)."""
        self.buffer.unpin(candidate.frame_idx)

    # -- bucle real ----------------------------------------------------

    def run(self, *, max_frames: int | None = None, stop: Callable[[], bool] | None = None,
            open_capture: Callable | None = None) -> int:
        """Bucle de lectura RTSP. Devuelve los fotogramas procesados."""
        import cv2

        if not self.url:
            raise RuntimeError("CameraWorker.run requiere una fuente RTSP (url)")
        opener = open_capture or cv2.VideoCapture
        cap = opener(self.url)
        processed = 0
        fallos = 0
        intervalo = 1.0 / self.fps
        ultimo = 0.0
        try:
            while True:
                if stop is not None and stop():
                    break
                ok, frame = cap.read()
                if not ok or frame is None:
                    fallos += 1
                    if fallos > self.reconnect_attempts:
                        break
                    try:
                        cap.release()
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(1.0)
                    cap = opener(self.url)
                    continue
                fallos = 0
                now = time.time()
                espera = intervalo - (now - ultimo)
                if espera > 0:
                    time.sleep(espera)
                ultimo = time.time()
                self.process_frame(frame)
                processed += 1
                if max_frames is not None and processed >= max_frames:
                    break
        finally:
            cap.release()
        return processed
