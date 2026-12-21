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

    # El búfer solo codifica JPEG a `buffer_fps` (2/s) y a plena calidad en los
    # candidatos: la mayoría de los fotogramas del rango llegan SIN JPEG
    # (`b""`). `cv2.imdecode` de un búfer vacío lanza y hacía fallar TODOS los
    # clips (0 codificados, decenas de fallos): se saltan los que no tienen
    # imagen en lugar de abortar el clip entero.
    imgs = []
    for _idx, _ts, jpeg in job.frames:
        if not jpeg:
            continue
        try:
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001 — un frame corrupto no tumba el clip
            continue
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
        retention_days: float = 4.0,
        clock: Callable[[], float] = time.time,
        frames_dump: int = 0,
        frames_quality: int = 80,
        cleanup_max_files: int | None = None,
        cleanup_time_budget_s: float | None = None,
    ):
        self.root = str(root)
        self.encoder = encoder or _default_encoder
        self.max_queue = max(1, int(max_queue))
        self.retention_s = float(retention_days) * 86400.0
        # D1 (V4.3): pasada de retención acotada (lotes) para no bloquear el
        # hilo de limpieza ni retener el GIL sobre decenas de miles de clips.
        if cleanup_max_files is None:
            try:
                cleanup_max_files = int(os.environ.get(
                    "RF_CLIP_CLEANUP_MAX_FILES", "5000"))
            except ValueError:
                cleanup_max_files = 5000
        if cleanup_time_budget_s is None:
            try:
                cleanup_time_budget_s = float(os.environ.get(
                    "RF_CLIP_CLEANUP_MAX_S", "30"))
            except ValueError:
                cleanup_time_budget_s = 30.0
        self.cleanup_max_files = max(0, int(cleanup_max_files))
        self.cleanup_time_budget_s = max(0.0, float(cleanup_time_budget_s))
        self.last_cleanup_truncated = False
        self.clock = clock
        # `frames_dump` > 0 guarda hasta N fotogramas repartidos del clip como
        # JPEG en `<root>/<local>/<cam>/<clip_id>/`. Sin esto el sidecar solo
        # lleva el NÚMERO de frames y el oráculo offline (`motor/audit/
        # oraculo_pases.py`) no puede re-analizar el clip: la verdad de
        # referencia para medir recall de pases quedaría a ciegas.
        self.frames_dump = max(0, int(frames_dump))
        self.frames_quality = min(100, max(1, int(frames_quality)))
        self.frames_written = 0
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
        frame_paths: list[str] = []
        if self.frames_dump and job.frames:
            frame_paths = self._dump_frames(job, out)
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
                    "frame_paths": frame_paths,
                    "frame_ts": [float(f[1]) for f in job.frames],
                    **job.meta,
                }, fh, ensure_ascii=False)
        except OSError:
            pass
        self.encoded += 1
        return True

    def _dump_frames(self, job: ClipJob, out: str) -> list[str]:
        """Guarda `frames_dump` fotogramas repartidos del clip (rutas absolutas).

        Muestreo uniforme (incluye siempre el primero y el último) para que el
        oráculo vea el clip completo y no solo el inicio. Los ficheros quedan
        junto al MP4 en `<clip_id>/`; `cleanup()` borra el directorio con el clip.
        """
        import os as _os

        n = len(job.frames)
        k = min(self.frames_dump, n)
        if k <= 0:
            return []
        # índices repartidos 0..n-1, sin repetir
        idxs = sorted({round(i * (n - 1) / max(1, k - 1)) for i in range(k)}) if k > 1 else [0]
        folder = _os.path.splitext(out)[0]
        _os.makedirs(folder, exist_ok=True)
        paths: list[str] = []
        # Los fotogramas del búfer YA son JPEG: se escriben tal cual. Re-codificar
        # (imdecode+imencode) 12 fotogramas de 1080p/4MP por clip costaba más CPU
        # que la propia inferencia y competía con ella (medido 2026-12-07).
        for i in idxs:
            frame_idx, ts, jpeg = job.frames[i]
            if not jpeg:
                continue
            name = f"{int(frame_idx):06d}_{int(float(ts) * 1000)}.jpg"
            path = _os.path.join(folder, name)
            try:
                with open(path, "wb") as fh:
                    fh.write(jpeg)
            except OSError:
                continue
            paths.append(path)
        self.frames_written += len(paths)
        return paths


    # -- retención ------------------------------------------------------

    def cleanup(self, *, is_referenced=None, now: float | None = None) -> dict:
        res = cleanup_files(
            self.root, max_age_s=self.retention_s, is_referenced=is_referenced,
            suffixes=(".mp4",), now=now,
            max_files=self.cleanup_max_files,
            time_budget_s=self.cleanup_time_budget_s,
        )
        self.last_cleanup_truncated = bool(res.get("truncated"))
        for p in res["removed"]:
            side = p + ".json"
            try:
                if os.path.isfile(side):
                    os.remove(side)
            except OSError:
                pass
            # Carpetas de fotogramas volcados (`frames_dump`): viven junto al MP4
            # y deben caducar con él.
            folder = os.path.splitext(p)[0]
            if os.path.isdir(folder):
                try:
                    import shutil

                    shutil.rmtree(folder, ignore_errors=True)
                except Exception:  # noqa: BLE001
                    pass
        # Huérfanos: carpetas de frames cuyo MP4 ya no existe y superan retención.
        if self.frames_dump:
            self._cleanup_orphan_frame_dirs(now)
        return res

    def _cleanup_orphan_frame_dirs(self, now: float | None = None) -> int:
        """Borra carpetas `<clip_id>/` sin MP4 y más antiguas que la retención."""
        import shutil

        now = self.clock() if now is None else float(now)
        removed = 0
        try:
            for local_dir in os.scandir(self.root):
                if not local_dir.is_dir():
                    continue
                for cam_dir in os.scandir(local_dir.path):
                    if not cam_dir.is_dir():
                        continue
                    for item in os.scandir(cam_dir.path):
                        if not item.is_dir():
                            continue
                        try:
                            age = now - item.stat().st_mtime
                        except OSError:
                            continue
                        if age < self.retention_s:
                            continue
                        if os.path.isfile(item.path + ".mp4"):
                            continue
                        shutil.rmtree(item.path, ignore_errors=True)
                        removed += 1
        except OSError:
            pass
        except Exception:  # noqa: BLE001 — la retención nunca rompe el pipeline
            pass
        return removed


    def stats(self) -> dict:
        return {
            "pending": self.pending(),
            "max_queue": self.max_queue,
            "encoded": self.encoded,
            "failed": self.failed,
            "dropped": self.dropped,
            "retention_days": round(self.retention_s / 86400.0, 2),
            "cleanup_max_files": self.cleanup_max_files,
            "cleanup_time_budget_s": self.cleanup_time_budget_s,
            "cleanup_truncated": bool(self.last_cleanup_truncated),
            "frames_dump": self.frames_dump,
            "frames_written": self.frames_written,
        }
