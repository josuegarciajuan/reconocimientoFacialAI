"""Tests de calidad barata por frame (F2b) — motor/core/frame_quality.py."""
from __future__ import annotations

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.core.frame_quality import FrameQuality, FrameQualityScorer  # noqa: E402


def _textured(h=120, w=160, seed=0, blur=0):
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
    if blur:
        img = cv2.GaussianBlur(img, (0, 0), blur)
    return img


def test_flat_frame_scores_low_sharpness():
    flat = np.full((120, 160, 3), 128, np.uint8)
    q = FrameQualityScorer().score(flat)
    assert q.lap_var == pytest.approx(0.0, abs=1e-6)
    assert q.sharp == 0.0
    assert isinstance(q, FrameQuality)


def test_sharp_scores_higher_than_blurred():
    s = FrameQualityScorer()
    q_sharp = s.score(_textured(seed=1, blur=0))
    s2 = FrameQualityScorer()
    q_blur = s2.score(_textured(seed=1, blur=3.0))
    assert q_sharp.lap_var > q_blur.lap_var
    assert q_sharp.sharp > q_blur.sharp


def test_motion_between_frames_reduces_steady():
    s = FrameQualityScorer(analysis_side=320)
    a = _textured(seed=2)
    b = np.roll(_textured(seed=3), 24, axis=1)
    s.score(a)
    q = s.score(b)
    assert q.steady < 1.0


def test_static_scene_is_steady():
    s = FrameQualityScorer()
    a = _textured(seed=4)
    s.score(a)
    q = s.score(a)
    assert q.steady == pytest.approx(1.0, abs=0.02)


def test_light_component_penalises_extremes():
    s_dark = FrameQualityScorer().score(np.full((60, 80, 3), 5, np.uint8))
    s_ok = FrameQualityScorer().score(np.full((60, 80, 3), 125, np.uint8))
    assert s_dark.light < s_ok.light
    assert s_ok.light == pytest.approx(1.0, abs=0.02)


def test_score_is_bounded_and_roi_fractional():
    s = FrameQualityScorer()
    q = s.score(_textured(seed=5), roi=(0.1, 0.1, 0.9, 0.9))
    assert 0.0 <= q.score <= 1.0
    q_full = s.score(_textured(seed=5), roi=(10, 10, 100, 100))
    assert 0.0 <= q_full.score <= 1.0


def test_reset_forgets_previous_frame():
    s = FrameQualityScorer()
    s.score(_textured(seed=6))
    s.reset()
    q = s.score(_textured(seed=7))
    assert q.steady == pytest.approx(1.0, abs=1e-6)


def test_as_dict_rounds():
    d = FrameQualityScorer().score(_textured(seed=8)).as_dict()
    assert set(d) == {"score", "sharp", "steady", "light", "lap_var", "mean_lum"}
    assert all(isinstance(v, float) for v in d.values())
