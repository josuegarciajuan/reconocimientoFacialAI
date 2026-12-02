"""Escritor de clips de evidencia (solo eventos útiles).

El vídeo **no** es una cola de análisis: se codifica de forma asíncrona desde los
fotogramas del búfer RAM al cerrar un evento con `keep_evidence` (cara, cruce o
alarma). Si el codificador falla, la identidad no se ve afectada: solo se pierde
el clip, y queda visible en las métricas.

Publicación atómica (`tmp` + `os.replace`) y retención por antigüedad con
referencias opcionales.
"""
from __future__ import annotations

import collections
import dataclasses
import json
import os
import threading
import time
from typing import Callable

from motor.core.retention import cleanup_files


def _safe(name: str) -> str:
    out = []
    for ch in str(name):
        out.append(ch if (ch.isalnum() or ch in "._-") else "_" + format(ord(ch), "x"))
    return "".join(out)


def _default_encoder(job: "ClipJob", tmp_path: str) -> bool:
    import cv2
    import numpy as np

    from motor.core.video import H264VideoWriter, VideoConfig

    imgs = []
    for _idx, _ts, jpeg in job.frames:
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            imgs.append(img)
    if not imgs:
        return False
    h, w = imgs[0].shape[:2]
    writer = H264VideoWriter(tmp_path, (w, h), int(job.fps),
                             VideoConfig(crf=23, fps=int(job.fps), preset="veryfast"))
    try:
        for img in imgs:
            if img.shape[:2] != (h, w):
                img = cv2.resize(img, (w, h))
            writer.write(img)
        return writer.close() is not None
    except Exception:  # noqa: BLE001
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass
        return False


@dataclasses.dataclass
class ClipJob:
    clip_id: str
    local_id: int
    camera_id: str
    event_id: str
    frames: list            # [(frame_idx, frame_ts, jpeg_bytes)]
    fps: int = 12
    meta: dict = dataclasses.field(default_factory=dict)


class ClipWriter:
    """Cola acotada de codificación de clips con publicación atómica."""

    def __init__(
        self,
        root: str,
        *,
        encoder: Callable[[ClipJob, str], bool] | None = None,
        max_queue: int = 32,
        retention_days: float = 7.0,
        clock: Callable[[], float] = time.time,
    ):
        self.root = str(root)
        self.encoder = encoder or _default_encoder
        self.max_queue = max(1, int(max_queue))
        self.retention_s = float(retention_days) * 86400.0
        self.clock = clock
        self._queue: "collections.deque[ClipJob]" = collections.deque()
        self._mutex = threading.Lock()
        self.encoded = 0
        self.failed = 0
        self.dropped = 0

    # -- cola -----------------------------------------------------------

    def submit(self, job: ClipJob) -> bool:
        with self._mutex:
            if len(self._queue) >= self.max_queue:
                self.dropped += 1
                return False
            self._queue.append(job)
            return True

    def pending(self) -> int:
        return len(self._queue)

    def drain(self) -> int:
        n = 0
        while True:
            with self._mutex:
                if not self._queue:
                    break
                job = self._queue.popleft()
            self._encode(job)
            n += 1
        return n

    # -- codificación ---------------------------------------------------

    def out_path(self, job: ClipJob) -> str:
        return os.path.join(self.root, str(job.local_id), str(job.camera_id),
                            _safe(job.clip_id) + ".mp4")

    def _encode(self, job: ClipJob) -> bool:
        out = self.out_path(job)
        if os.path.isfile(out):
            self.encoded += 1
            return True
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        try:
            ok = bool(self.encoder(job, tmp))
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            self.failed += 1
            return False
        os.replace(tmp, out)
        try:
            with open(out + ".json", "w", encoding="utf-8") as fh:
                json.dump({
                    "clip_id": job.clip_id,
                    "event_id": job.event_id,
                    "local_id": job.local_id,
                    "camera_id": job.camera_id,
                    "frames": len(job.frames),
                    "fps": job.fps,
                    "created": self.clock(),
                    **job.meta,
                }, fh, ensure_ascii=False)
        except OSError:
            pass
        self.encoded += 1
        return True

    # -- retención ------------------------------------------------------

    def cleanup(self, *, is_referenced=None, now: float | None = None) -> dict:
        res = cleanup_files(
            self.root, max_age_s=self.retention_s, is_referenced=is_referenced,
            suffixes=(".mp4",), now=now,
        )
        for p in res["removed"]:
            side = p + ".json"
            try:
                if os.path.isfile(side):
                    os.remove(side)
            except OSError:
                pass
        return res

    def stats(self) -> dict:
        return {
            "pending": self.pending(),
            "max_queue": self.max_queue,
            "encoded": self.encoded,
            "failed": self.failed,
            "dropped": self.dropped,
            "retention_days": round(self.retention_s / 86400.0, 2),
        }
