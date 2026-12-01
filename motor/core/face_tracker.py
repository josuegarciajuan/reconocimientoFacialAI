"""Tracking ligero de caras para muestreo inteligente — motor/core/face_tracker.py

Complementa `motor/cruces.py` (que ya hace tracking de contornos para cruces de línea) con un
rastreador pensado para decidir CUÁNDO volver a llamar a RetinaFace:

- Asocia detecciones consecutivas por IoU (sin dependencias nuevas).
- Propaga la caja entre detecciones con flujo óptico de Lucas-Kanade sobre puntos internos
  (funciona también sin keypoints; con `kps` de RetinaFace es más estable).
- Guarda la mejor calidad vista (`FrameQuality.score` recibida del llamador) y expone
  `needs_detection()` para que la estrategia silencie un track ya resuelto y solo re-detecte
  cuando mejore la señal (se acerca), al caducar la pista o si la caja sale del frame.

No decide nada de identidad/embeddings: es geometría temporal y estado de calidad.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np


def iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0 else 0.0


def _kps_array(kps):
    """Landmarks como (N,2) float32, o None si no son utilizables."""
    if kps is None:
        return None
    arr = np.asarray(kps, dtype=np.float32)
    if arr.size < 2 or arr.ndim < 2:
        return None
    arr = arr.reshape(-1, 2)
    return arr if arr.shape[0] >= 1 else None


def _bbox_area(b) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


@dataclass
class FaceTrack:
    track_id: int
    bbox: tuple[float, float, float, float]
    last_det: float                # timestamp de la última detección real
    births: float                  # timestamp de creación
    kps: np.ndarray | None = None
    best_quality: float = 0.0      # mejor FrameQuality.score vista en el track
    quality_at: float = -1e9       # timestamp de esa mejor calidad
    hits: int = 1
    misses: int = 0
    age: int = 0                   # frames desde la última detección real
    first_quality: float = 0.0     # calidad del primer frame del track (para "respuesta rápida")
    suppressed_until: float = 0.0
    points: np.ndarray | None = None
    _prev_gray: np.ndarray | None = field(default=None, repr=False)

    # -- estado -------------------------------------------------------------
    def area(self) -> float:
        return _bbox_area(self.bbox)

    def center(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox
        return (x1 + x2) / 2.0, (y1 + y2) / 2.0


class FaceTracker:
    """Tracker IoU + propagación por flujo óptico, con estado de calidad por track."""

    def __init__(self, iou_match: float = 0.3, max_age: int = 25,
                 min_good_quality: float = 0.55, quality_cooldown_s: float = 2.5,
                 recheck_growth: float = 1.12, lk_max_points: int = 24):
        self.iou_match = float(iou_match)
        self.max_age = int(max_age)         # frames sin detección antes de descartar el track
        self.min_good_quality = float(min_good_quality)
        self.quality_cooldown_s = float(quality_cooldown_s)
        self.recheck_growth = float(recheck_growth)   # área x este factor => se acerca => re-detectar
        self.lk_max_points = int(lk_max_points)
        self.tracks: dict[int, FaceTrack] = {}
        self._next_id = 1

    # ------------------------------------------------------------------ utilidades
    def _track_points(self, t: FaceTrack, gray: np.ndarray) -> np.ndarray:
        kps = t.kps
        if kps is not None:
            arr = np.asarray(kps, dtype=np.float32).reshape(-1, 2)
            if arr.shape[0] >= 1:
                return arr.reshape(-1, 1, 2)
        x1, y1, x2, y2 = t.bbox
        n = max(1, self.lk_max_points // 4)
        xs = np.linspace(x1 + (x2 - x1) * 0.2, x1 + (x2 - x1) * 0.8, n)
        ys = np.linspace(y1 + (y2 - y1) * 0.2, y1 + (y2 - y1) * 0.8, n)
        grid = np.array([[(x, y)] for y in ys for x in xs], dtype=np.float32)
        return grid

    # ------------------------------------------------------------------ API
    def reset(self) -> None:
        self.tracks.clear()

    def update(self, gray: np.ndarray, detections: list[tuple], ts: float) -> None:
        """Asocia detecciones reales `[(bbox, quality, kps|None), ...]` a los tracks.

        Las detecciones que no emparejan crean track nuevo. Los tracks no emparejados
        incrementan `misses` y `age`; se eliminan al superar `max_age`.
        """
        unmatched = set(self.tracks.keys())
        used_tracks: set[int] = set()
        for det in detections:
            if len(det) < 3:
                det = tuple(det) + (None,)
            bbox, quality, kps = det
            best_id, best_iou = None, 0.0
            for tid in unmatched:
                if tid in used_tracks:
                    continue
                ov = iou(self.tracks[tid].bbox, bbox)
                if ov > best_iou:
                    best_id, best_iou = tid, ov
            if best_id is not None and best_iou >= self.iou_match:
                t = self.tracks[best_id]
                prev_area = t.area()
                t.bbox = tuple(float(v) for v in bbox)
                t.last_det = ts
                t.hits += 1
                t.misses = 0
                t.age = 0
                t.kps = _kps_array(kps)
                self._note_quality(t, float(quality), ts, prev_area)
                used_tracks.add(best_id)
            else:
                t = FaceTrack(track_id=self._next_id, bbox=tuple(float(v) for v in bbox),
                              last_det=ts, births=ts,
                              kps=_kps_array(kps),
                              best_quality=float(quality), quality_at=ts,
                              first_quality=float(quality),
                              suppressed_until=ts + self.quality_cooldown_s)
                self._next_id += 1
                self.tracks[t.track_id] = t
        # tracks sin detección este frame
        for tid, t in list(self.tracks.items()):
            if tid in used_tracks:
                continue
            t.misses += 1
            t.age += 1
            if t.misses > self.max_age:
                del self.tracks[tid]
        for t in self.tracks.values():
            t._prev_gray = gray

    def _note_quality(self, t: FaceTrack, quality: float, ts: float, prev_area: float) -> None:
        """Actualiza la mejor calidad y gestiona el enfriamiento del track."""
        grew = prev_area > 0 and t.area() > prev_area * self.recheck_growth
        if quality > t.best_quality:
            t.best_quality = quality
            t.quality_at = ts
            t.suppressed_until = ts + self.quality_cooldown_s
        elif grew:
            # La cara se acerca (mejor tamaño efectivo): merece otra pasada aunque ya estuviera
            # resuelta, porque el crop nuevo será más grande y más útil para la identidad.
            t.suppressed_until = min(t.suppressed_until, ts)

    def propagate(self, gray: np.ndarray, ts: float) -> None:
        """Mueve las cajas de los tracks sin detección con flujo óptico hacia delante."""
        if not self.tracks:
            return
        for t in self.tracks.values():
            prev = t._prev_gray
            if prev is None:
                continue
            pts = self._track_points(t, prev)
            try:
                nxt, st, _err = cv2.calcOpticalFlowPyrLK(
                    prev, gray, pts, None,
                    winSize=(15, 15), maxLevel=2,
                    criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 10, 0.03),
                )
            except cv2.error:
                continue
            if nxt is None or st is None:
                continue
            good = st.reshape(-1) == 1
            if int(good.sum()) < max(1, len(pts) // 4):
                continue
            dx = float(np.median(nxt.reshape(-1, 2)[good][:, 0] - pts.reshape(-1, 2)[good][:, 0]))
            dy = float(np.median(nxt.reshape(-1, 2)[good][:, 1] - pts.reshape(-1, 2)[good][:, 1]))
            x1, y1, x2, y2 = t.bbox
            t.bbox = (x1 + dx, y1 + dy, x2 + dx, y2 + dy)
            if t.kps is not None:
                t.kps = t.kps + np.array([dx, dy], dtype=np.float32)
            t._prev_gray = gray

    def note_frame_quality(self, quality: float, ts: float) -> None:
        """Registra la calidad del frame para recién llegados (respuesta rápida)."""
        for t in self.tracks.values():
            if t.hits == 1 and quality > t.first_quality:
                t.first_quality = quality

    def needs_detection(self, ts: float, min_interval_s: float = 0.0) -> bool:
        """True si merece la pena una pasada de detección ahora.

        Reglas (en orden):
        1. Hay tracks sin resolver (best_quality < `min_good_quality`) que no estén frescos.
        2. La pista de un track resuelto ha caducado y sigue visible.
        3. Algún track lleva demasiado tiempo sin detección real (deriva de la caja).
        `min_interval_s` impone la cadencia mínima global (equivale a `face_every` en tiempo).
        """
        now_ok = [t for t in self.tracks.values() if (ts - t.last_det) >= min_interval_s]
        if not now_ok:
            return False
        for t in now_ok:
            if t.best_quality < self.min_good_quality:
                return True
            if ts >= t.suppressed_until:
                return True
            if t.age >= max(2, self.max_age // 2):
                return True
        return False

    def stable_tracks(self) -> list[FaceTrack]:
        return [t for t in self.tracks.values() if t.hits >= 2]
