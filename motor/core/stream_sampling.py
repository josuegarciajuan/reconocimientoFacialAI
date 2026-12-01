"""Estrategias de muestreo de caras sobre un flujo continuo — motor/core/stream_sampling.py

Implementa las estrategias A-E de la Fase 2 del plan (`/root/.opencode/plan/2026-12-01-...`)
y la F (ventana + mejor candidato por calidad, F2b). Todas comparten la misma entrada
(frame, t) y la misma salida (detecciones), cambiando SOLO cuándo se llama al detector caro.
Eso permite medir en el banco offline recall y coste con el mismo código que correrá en el
lector en directo de la Fase 3.

Contrato del detector caro (inyectable, para tests y para `analyze` real):

    def detect(frame, roi=None) -> list[tuple[bbox, kps|None]]

- `bbox`: (x1, y1, x2, y2) en coordenadas del frame completo.
- `kps`: landmarks (5x2) si están disponibles; opcional. La calidad de la cara la mide el
  llamador con `face_sharpness`/`quality.py`; aquí las estrategias solo deciden CUÁNDO
  se infiere. El detector barato (`cheap_detect`) tiene el mismo contrato y se usa como
  puerta (B) y en el análisis de ROI.

La calidad a nivel de FRAME (sin cara) la calcula `FrameQualityScorer` (frame_quality.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from .face_tracker import FaceTracker
from .frame_quality import FrameQuality, FrameQualityScorer


@dataclass
class StreamFrameResult:
    detections: list = field(default_factory=list)   # [(bbox, kps|None)]
    ran_detector: bool = False
    ran_cheap: bool = False
    quality: FrameQuality | None = None
    reason: str = ""


def as_array(frame):
    """Frame como ndarray (acepta ndarray, subclases y objetos con `__array__`)."""
    if isinstance(frame, np.ndarray):
        return frame
    conv = getattr(frame, "__array__", None)
    return np.asarray(conv() if callable(conv) else frame)


def _gray(frame):
    arr = as_array(frame)
    return cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr


class SamplingStrategy:
    """Base: contadores de coste y API `step()`."""

    name = "base"

    def __init__(self, fps: float = 10.0):
        self.fps = float(fps) if fps and fps > 0 else 10.0
        self.frames = 0
        self.detector_calls = 0
        self.cheap_calls = 0

    def reset(self) -> None:
        self.frames = 0
        self.detector_calls = 0
        self.cheap_calls = 0

    def step(self, frame, ts: float, detect, cheap_detect=None) -> StreamFrameResult:
        raise NotImplementedError

    # ------------------------------------------------------------------ helpers
    def _call_detector(self, frame, detect, roi=None) -> list:
        self.detector_calls += 1
        got = detect(frame, roi=roi) if roi is not None else detect(frame)
        out = []
        for d in got or []:
            if len(d) < 2:
                d = (d[0], None)
            out.append((d[0], d[1]))
        return out

    @property
    def calls_per_frame(self) -> float:
        return self.detector_calls / max(1, self.frames)

    @property
    def calls_per_second(self) -> float:
        return self.calls_per_frame * self.fps

    @property
    def effective_every(self) -> float:
        """`face_every` equivalente que habría hecho falta para el mismo coste."""
        return 1.0 / self.calls_per_frame if self.detector_calls else float("inf")


class StrategyAEveryN(SamplingStrategy):
    """A — línea base del modo clip: detector caro 1 de cada N (`face_every`)."""

    name = "A_face_every"

    def __init__(self, every: int = 2, fps: float = 10.0):
        super().__init__(fps)
        self.every = max(1, int(every))

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        if (self.frames - 1) % self.every:
            return StreamFrameResult()
        return StreamFrameResult(detections=self._call_detector(frame, detect),
                                 ran_detector=True, reason="cadencia")


class StrategyBTwoStage(SamplingStrategy):
    """B — pasada barata (det@640) como puerta; la cara solo si hay candidato."""

    name = "B_two_stage"

    def __init__(self, every: int = 1, fps: float = 10.0, roi_margin: float = 0.25):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.roi_margin = float(roi_margin)

    def _roi_from(self, cheap: list, w: int, h: int):
        if not cheap:
            return None
        xs1 = min(float(b[0][0]) for b in cheap)
        ys1 = min(float(b[0][1]) for b in cheap)
        xs2 = max(float(b[0][2]) for b in cheap)
        ys2 = max(float(b[0][3]) for b in cheap)
        mw, mh = (xs2 - xs1) * self.roi_margin, (ys2 - ys1) * self.roi_margin
        return (max(0, int(xs1 - mw)), max(0, int(ys1 - mh)),
                min(w, int(xs2 + mw)), min(h, int(ys2 + mh)))

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        if cheap_detect is None or (self.frames - 1) % self.every:
            return StreamFrameResult()
        self.cheap_calls += 1
        cheap = list(cheap_detect(frame) or [])
        if not cheap:
            return StreamFrameResult(ran_cheap=True, reason="puerta_sin_cara")
        h, w = as_array(frame).shape[:2]
        roi = self._roi_from(cheap, w, h)
        return StreamFrameResult(detections=self._call_detector(frame, detect, roi=roi),
                                 ran_detector=True, ran_cheap=True, reason="puerta_cara")


class StrategyCTracked(SamplingStrategy):
    """C — detectar cada N y seguir con tracker (IoU + flujo óptico) entre medias."""

    name = "C_tracked"

    def __init__(self, every: int = 10, fps: float = 10.0, **tracker_kw):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.scorer = FrameQualityScorer()
        self.tracker = FaceTracker(**tracker_kw)

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        g = _gray(frame)
        if ((self.frames - 1) % self.every) == 0:
            dets = self._call_detector(frame, detect)
            q = self.scorer.score(frame).score
            self.tracker.update(g, [(d[0], q, d[1]) for d in dets], ts)
            return StreamFrameResult(detections=dets, ran_detector=True, reason="cadencia")
        self.tracker.propagate(g, ts)
        return StreamFrameResult(reason="tracker")


class StrategyDQuality(SamplingStrategy):
    """D — C + no inferir en tracks ya resueltos (calidad suficiente) hasta que caduquen."""

    name = "D_quality"

    def __init__(self, every: int = 1, fps: float = 10.0, min_good_quality: float = 0.55,
                 quality_cooldown_s: float = 2.5, max_age: int = 25):
        super().__init__(fps)
        self.every = max(1, int(every))
        self.scorer = FrameQualityScorer()
        self.tracker = FaceTracker(min_good_quality=min_good_quality,
                                   quality_cooldown_s=quality_cooldown_s, max_age=max_age)

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        g = _gray(frame)
        q = self.scorer.score(frame)
        self.tracker.propagate(g, ts)
        due = ((self.frames - 1) % self.every) == 0
        if due and (not self.tracker.tracks or self.tracker.needs_detection(ts)):
            dets = self._call_detector(frame, detect)
            # La calidad de la CARA necesita el bbox: la mide el llamador (quality.py).
            # Aquí se propaga la calidad del FRAME como cota superior provisional.
            self.tracker.update(g, [(d[0], q.score, d[1]) for d in dets], ts)
            return StreamFrameResult(detections=dets, ran_detector=True, quality=q,
                                     reason="track_inestable")
        self.tracker.note_frame_quality(q.score, ts)
        return StreamFrameResult(quality=q, reason="track_estable")


class StrategyEWindowBest(SamplingStrategy):
    """E (F2b) — ventana + mejor candidato por calidad, con presupuesto K por ventana.

    Cada frame se puntúa barato con `FrameQualityScorer` (sin inferencia). La ventana
    (`window_s`) acumula candidatos; al cerrarse se pasa el detector caro solo a los K
    mejores. Se cierra antes de tiempo cuando hay alguien sin resolver y el frame actual
    ya es un buen candidato (`score >= min_candidate_quality`), lo que da respuesta rápida
    sin gastar una inferencia en un frame barrido.
    """

    name = "E_window_best"

    def __init__(self, window_s: float = 1.0, k: int = 1, fps: float = 10.0,
                 min_good_quality: float = 0.55, quality_cooldown_s: float = 2.5,
                 max_age: int = 25, min_candidate_quality: float = 0.6,
                 max_calls_per_window: int = 3,
                 scorer: FrameQualityScorer | None = None):
        super().__init__(fps)
        self.window_s = max(0.05, float(window_s))
        self.k = max(1, int(k))
        self.min_candidate_quality = float(min_candidate_quality)
        self.max_calls_per_window = max(1, int(max_calls_per_window))
        self.scorer = scorer or FrameQualityScorer()
        self.tracker = FaceTracker(min_good_quality=min_good_quality,
                                   quality_cooldown_s=quality_cooldown_s, max_age=max_age)
        self._window_start: float | None = None
        self._candidates: list[tuple[float, object, FrameQuality]] = []

    def reset(self) -> None:
        super().reset()
        self.tracker.reset()
        self.scorer.reset()
        self._window_start = None
        self._candidates = []

    def _flush(self, ts: float, detect, budget: int) -> tuple[list, int, int]:
        cand = self._candidates
        self._candidates = []
        n = len(cand)
        cand.sort(key=lambda c: c[0], reverse=True)
        dets_out: list = []
        picked = 0
        for score, cand_frame, cand_q in cand:
            if picked >= budget:
                break
            # Si ya hay un track resuelto que no toca revisar, no se gasta presupuesto.
            if picked > 0 and self.tracker.tracks and not self.tracker.needs_detection(ts):
                break
            dets = self._call_detector(cand_frame, detect)
            self.tracker.update(_gray(cand_frame),
                                [(d[0], float(score), d[1]) for d in dets], ts)
            dets_out.extend(dets)
            picked += 1
        return dets_out, picked, n

    def step(self, frame, ts, detect, cheap_detect=None):
        self.frames += 1
        q = self.scorer.score(frame)
        self._candidates.append((q.score, frame, q))
        result = StreamFrameResult(quality=q)
        if self._window_start is None:
            self._window_start = ts
        tracker = self.tracker
        if tracker.tracks:
            tracker.propagate(_gray(frame), ts)
        unresolved = (not tracker.tracks) or any(
            t.best_quality < tracker.min_good_quality for t in tracker.tracks.values())
        urgent = unresolved and q.score >= self.min_candidate_quality
        window_full = (ts - self._window_start) >= self.window_s
        if urgent or window_full:
            # Urgente: todos los candidatos (respuesta rápida). Ventana: solo los K mejores.
            budget = len(self._candidates) if urgent else self.k
            budget = min(budget, self.max_calls_per_window)
            dets, picked, n = self._flush(ts, detect, budget)
            result.detections = dets
            result.ran_detector = picked > 0
            result.reason = ("urgente_" if urgent else "ventana_") + f"de_{n}"
            self._window_start = ts
        else:
            tracker.note_frame_quality(q.score, ts)
            result.reason = "acumulando_ventana"
        return result


def defaults_from_env(ruta: str | None = None) -> dict:
    """Parámetros de muestreo desde `.env` (`RF_STREAM_*`), con los defaults del código.

    Se usa en el banco y en el futuro lector en directo para que las pruebas y producción
    compartan exactamente los mismos valores sin duplicar constantes.
    """
    from .env import get, get_float, get_int

    return {
        "window_s": get_float(ruta, "RF_STREAM_WINDOW_S", 1.0),
        "k": get_int(ruta, "RF_STREAM_WINDOW_K", 1),
        "quality_cooldown_s": get_float(ruta, "RF_STREAM_QUALITY_COOLDOWN_S", 2.5),
        "min_good_quality": get_float(ruta, "RF_STREAM_MIN_GOOD_QUALITY", 0.55),
        "min_candidate_quality": get_float(ruta, "RF_STREAM_MIN_CANDIDATE_QUALITY", 0.6),
        "sharp_ref": get_float(ruta, "RF_BENCH_SHARP_REF", 200.0),
        "bench_dir": get(ruta, "RF_STREAM_BENCH_DIR", "motor/sandbox_stream/banco"),
    }
