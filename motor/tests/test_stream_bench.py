"""Tests del banco offline (motor/scripts/stream_bench/bench.py) con detector sintético."""
from __future__ import annotations

import os

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.scripts.stream_bench.bench import (  # noqa: E402
    ClipReference, Pass, build_reference, make_strategy, read_frames, replay,
)


def _write_clip(path, n=30, fps=10.0, w=320, h=240, size=96):
    frames = []
    for i in range(n):
        frame = np.full((h, w, 3), 30, np.uint8)
        x = 40 + 2 * i
        y = 80
        # la cara se agranda/encoge para simular nitidez: área grande = buena calidad
        half = 16 + (8 if i % 4 == 0 else 0)
        cv2.rectangle(frame, (x - half, y - half), (x + half, y + half), (255, 255, 255), -1)
        # detalle interno (textura) para que la nitidez tenga sentido
        cv2.line(frame, (x - half + 4, y), (x + half - 4, y), (0, 0, 0), 1)
        frames.append(frame)
    # writer MJPG/.avi es más portable que mp4v en este venv
    path = os.path.splitext(path)[0] + ".avi"
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), fps, (w, h))
    assert vw.isOpened()
    for frame in frames:
        vw.write(frame)
    vw.release()
    return path


class ThresholdDetector:
    """Detector sintético: encuentra el rectángulo blanco; calidad ~ área."""

    def __init__(self, min_area=400):
        self.calls = 0
        self.min_area = min_area

    def __call__(self, frame, roi=None):
        self.calls += 1
        img = frame if isinstance(frame, np.ndarray) else np.asarray(frame)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        _t, mask = cv2.threshold(gray, 180, 255, cv2.THRESH_BINARY)
        _n, _labels, stats, _c = cv2.connectedComponentsWithStats(mask, 8)
        out = []
        for k in range(1, _n):
            x, y, w, h, area = stats[k]
            if area < self.min_area:
                continue
            out.append(((float(x), float(y), float(x + w), float(y + h)),
                        float(min(1.0, area / 3000.0)), None))
        return out


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    p = str(tmp_path_factory.mktemp("bench") / "cam_2026-01-01_10.00.00")
    return _write_clip(p, n=30)


def test_read_frames_yields_all(clip):
    frames = list(read_frames(clip))
    assert len(frames) >= 25
    assert frames[1][0] == 1


def test_build_reference_groups_passes(clip):
    ref = build_reference(clip, gap_s=5.0, detector=ThresholdDetector())
    assert 25 <= ref.frames <= 30
    assert len(ref.passes) == 1
    p = ref.passes[0]
    assert p.start_frame == 0 and p.end_frame >= 25
    assert p.best_quality > 0.1
    assert ref.boxes, "la referencia debe guardar las cajas por frame"


def test_reference_roundtrip(clip):
    ref = build_reference(clip, gap_s=5.0, detector=ThresholdDetector())
    again = ClipReference.from_dict(ref.as_dict())
    assert again.clip == ref.clip
    assert len(again.passes) == len(ref.passes)
    assert set(again.boxes) == set(ref.boxes)


def test_replay_compares_strategy_against_reference(clip):
    det = ThresholdDetector()
    ref = build_reference(clip, gap_s=5.0, detector=ThresholdDetector())
    r = replay(clip, ref, "A@2", detector=det)
    assert r["strategy"] == "A@2"
    assert r["passes"] == 1
    assert r["recall_paso"] == 1.0
    assert 0.0 < r["calidad_relativa_mediana"] <= 1.0
    assert r["inferencias"] == (len(list(read_frames(clip))) + 1) // 2
    assert 1.8 <= r["face_every_equivalente"] <= 2.2


def test_target_strategy_e_is_efficient(clip):
    ref = build_reference(clip, gap_s=5.0, detector=ThresholdDetector())
    r = replay(clip, ref, "E@1.0", detector=ThresholdDetector())
    assert r["recall_paso"] == 1.0
    assert r["inferencias"] <= 6
    assert r["calidad_relativa_mediana"] >= 0.9


def test_make_strategy_names():
    assert make_strategy("A@3", 10).every == 3
    assert make_strategy("C@7", 10).every == 7
    assert make_strategy("E@0.5", 10).window_s == 0.5
    with pytest.raises(SystemExit):
        make_strategy("Z", 10)
