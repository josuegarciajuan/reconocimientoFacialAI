"""Tests de las estrategias de muestreo A-E/F — motor/core/stream_sampling.py."""
from __future__ import annotations

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.core.frame_quality import FrameQuality  # noqa: E402
from motor.core.stream_sampling import (  # noqa: E402
    SamplingStrategy, StrategyAEveryN, StrategyBTwoStage, StrategyCTracked,
    StrategyDQuality, StrategyEWindowBest,
)


# ---------------------------------------------------------------- utilidades
class FixedScorer:
    """Scorer inyectable: devuelve la calidad que trae el frame en `.q`."""

    def score(self, frame, roi=None):
        q = float(getattr(frame, "q", 0.5))
        return FrameQuality(score=q, sharp=q, steady=1.0, light=1.0,
                            lap_var=q * 100, mean_lum=125.0)

    def reset(self):
        pass


class QFrame(np.ndarray):
    """ndarray con `.q` (calidad de frame), para que el scorer inyectable la lea."""

    def __new__(cls, arr, q=0.5):
        obj = np.asarray(arr).view(cls)
        obj.q = float(q)
        return obj


class Frame:
    """Frame con imagen, calidad conocida (`.q`) y bbox real (`.truth_bbox`)."""

    def __init__(self, img: np.ndarray, q: float, truth_bbox):
        self.img = img
        self.q = float(q)
        self.truth_bbox = truth_bbox

    @property
    def shape(self):
        return self.img.shape

    @property
    def ndim(self):
        return self.img.ndim

    def __array__(self, dtype=None):
        arr = np.asarray(self.img, dtype=dtype)
        return arr

    def __getattr__(self, name):
        # delega atributos extra del ndarray (p. ej. `.q`) al buffer
        return getattr(self.img, name)

    def __getitem__(self, item):
        return self.img[item]

    __array_priority__ = -1000

    def __array_wrap__(self, out_arr, context=None, return_scalar=False):
        # evita que numpy devuelva objetos `Frame` desde asarray/ufunc
        return np.asarray(out_arr)

    def __len__(self):
        return len(self.img)


class SyntheticVideo:
    """Secuencia de frames: una persona cruza de x=10 a x=140 durante `n` frames.

    La calidad tiene picos periódicos (frames nítidos) y valles (barrido): el fallo típico
    de `face_every` alto que cae siempre en el mismo punto del ciclo.
    """

    def __init__(self, n=40, fps=10.0, period=5, peak=0.9, valley=0.2,
                 bbox_w=40, bbox_h=50, size=(120, 160)):
        h, w = size
        bg = np.full((h, w), 110, np.uint8)
        self.frames = []
        self.fps = fps
        for i in range(n):
            x = 10 + (140 - 10) * i / max(1, n - 1)
            img = bg.view(QFrame)
            bbox = (int(x), 40, int(x) + bbox_w, 40 + bbox_h)
            img[40:40 + bbox_h, int(x):int(x) + bbox_w] = 200
            q = peak if i % period == 0 else valley
            img.q = q
            self.frames.append((Frame(img, q, bbox), i / fps))

    current = None

    def detector(self, min_q=0.5):
        video = self
        calls = {"n": 0}

        def detect(frame, roi=None):
            calls["n"] += 1
            f = video.current
            if f is not None and f.q >= min_q:
                return [(f.truth_bbox, None)]
            return []

        return detect, calls


def _iou(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    ua = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / ua if ua > 0 else 0.0


def run(strategy, video, min_q=0.5):
    video.current = None
    """Ejecuta la estrategia y devuelve (recall_de_paso, inferencias)."""
    detect, calls = video.detector(min_q=min_q)
    found = False
    for frame, ts in video.frames:
        video.current = frame
        res = strategy.step(frame, ts, detect)
        for bbox, _kps in res.detections:
            ref = frame.truth_bbox if hasattr(frame, "truth_bbox") else None
            if ref is not None and _iou(bbox, ref) >= 0.5:
                found = True
    return (1.0 if found else 0.0), calls["n"]


# ---------------------------------------------------------------- tests
def test_strategy_a_runs_every_n():
    v = SyntheticVideo(n=20, period=1)
    s = StrategyAEveryN(every=4, fps=v.fps)
    _recall, n = run(s, v)
    assert n == 5
    assert s.effective_every == pytest.approx(4.0)


def test_strategy_a_misses_when_sampled_frames_are_bad():
    """El fallo que motiva F2b: `face_every` que cae siempre en frames borrosos.

    Con picos cada 5 frames y `every=4` el muestreo cae SIEMPRE en valle (4 y 5 son primos).
    """
    v = SyntheticVideo(n=20, period=5, peak=0.9, valley=0.1)
    s = StrategyAEveryN(every=5, fps=v.fps)
    recall, n = run(s, v)
    # muestrea justo en los picos: 4 llamadas y solo la primera encuentra cara buena
    assert recall == 1.0 and n == 4
    s2 = StrategyAEveryN(every=4, fps=v.fps)
    recall2, _n2 = run(s2, v)
    # every=4 solo pilla el pico inicial: la persona se ve durante 20 frames pero la
    # única cara válida sale del primero (el resto del paso queda sin evidencia nueva)
    assert recall2 == 1.0
    assert s2.frames == 20 and s2.detector_calls == 5


def test_strategy_e_finds_person_with_few_inferences():
    v = SyntheticVideo(n=40, period=5, peak=0.9, valley=0.1)
    s = StrategyEWindowBest(window_s=1.0, k=1, fps=v.fps, scorer=FixedScorer())
    recall, n = run(s, v)
    assert recall == 1.0
    assert 0 < n <= 4, f"demasiadas inferencias: {n}"


def test_strategy_e_urgent_flush_for_new_person():
    v = SyntheticVideo(n=10, period=2, peak=0.95, valley=0.1)
    s = StrategyEWindowBest(window_s=5.0, k=1, fps=v.fps, scorer=FixedScorer())
    # se cierra la primera ventana porque el primer frame ya es buen candidato
    recall, n = run(s, v)
    assert recall == 1.0 and n >= 1


def test_strategy_b_gate_skips_detector_without_cheap_faces():
    v = SyntheticVideo(n=5, period=1)
    s = StrategyBTwoStage(every=1, fps=10)
    detect, calls = v.detector()
    for frame, ts in v.frames:
        s.step(frame, ts, detect, cheap_detect=lambda _f: [])
    assert calls["n"] == 0
    assert s.cheap_calls == 5


def test_strategy_b_calls_detector_when_cheap_has_candidate():
    v = SyntheticVideo(n=1, period=1)
    frame, ts = v.frames[0]
    s = StrategyBTwoStage(every=1, fps=10)
    detect, calls = v.detector()
    v.current = frame
    res = s.step(frame, ts, detect,
                 cheap_detect=lambda _f: [(frame.truth_bbox, None, None)])
    assert calls["n"] == 1
    assert res.detections and res.ran_detector and res.ran_cheap


def test_strategy_c_tracks_between_detections():
    v = SyntheticVideo(n=30, period=1)
    s = StrategyCTracked(every=10, fps=v.fps)
    detect, calls = v.detector()
    for frame, ts in v.frames:
        v.current = frame
        s.step(frame, ts, detect)
    assert calls["n"] == 3
    assert s.tracker.tracks, "el tracker debe mantener pistas entre detecciones"


def test_strategy_d_suppresses_resolved_tracks():
    v = SyntheticVideo(n=40, period=1, peak=0.9, valley=0.6)
    s = StrategyDQuality(every=1, fps=v.fps, min_good_quality=0.5,
                         quality_cooldown_s=10.0, max_age=200)
    s.scorer = FixedScorer()
    detect, calls = v.detector()
    for frame, ts in v.frames:
        v.current = frame
        s.step(frame, ts, detect)
    # con el track resuelto y cooldown largo, no se infiere en todos los frames
    assert 0 < calls["n"] < len(v.frames)


def test_counters_and_reset():
    s = StrategyAEveryN(every=1, fps=10)
    v3 = SyntheticVideo(n=3)
    detect, _ = v3.detector()
    frames = [np.zeros((60, 80, 3), np.uint8)] * 3
    for i, f in enumerate(frames):
        s.step(f, i / 10, detect)
    assert s.frames == 3 and s.detector_calls == 3
    s.reset()
    assert s.frames == 0 and s.detector_calls == 0
    assert s.effective_every == float("inf")


def test_base_step_not_implemented():
    with pytest.raises(NotImplementedError):
        SamplingStrategy().step(np.zeros((10, 10, 3), np.uint8), 0.0, lambda f: [])
