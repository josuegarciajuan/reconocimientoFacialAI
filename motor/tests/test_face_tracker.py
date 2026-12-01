"""Tests del tracker ligero de caras — motor/core/face_tracker.py."""
from __future__ import annotations

import numpy as np
import pytest

from motor.core.face_tracker import FaceTracker, FaceTrack, iou


def _gray(h=160, w=240, seed=0):
    cv2 = pytest.importorskip("cv2")
    rng = np.random.default_rng(seed)
    return cv2.GaussianBlur(rng.integers(0, 255, (h, w), dtype=np.uint8), (0, 0), 1.0)


def _shift(gray, dx, dy):
    cv2 = pytest.importorskip("cv2")
    m = np.float32([[1, 0, dx], [0, 1, dy]])
    return cv2.warpAffine(gray, m, (gray.shape[1], gray.shape[0]))


def test_iou_identical_and_disjoint():
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)
    assert iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0
    assert 0 < iou((0, 0, 10, 10), (5, 0, 15, 10)) < 1


def test_new_detection_creates_track():
    t = FaceTracker()
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.8, None)], ts=0.0)
    assert len(t.tracks) == 1
    tr = next(iter(t.tracks.values()))
    assert tr.hits == 1 and tr.best_quality == 0.8


def test_matching_detection_updates_same_track():
    t = FaceTracker()
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.8, None)], ts=0.0)
    tid = next(iter(t.tracks))
    t.update(g, [((12, 11, 62, 61), 0.9, None)], ts=0.1)
    assert list(t.tracks) == [tid]
    assert t.tracks[tid].hits == 2
    assert t.tracks[tid].best_quality == pytest.approx(0.9)


def test_track_expires_after_max_age():
    t = FaceTracker(max_age=3)
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.8, None)], ts=0.0)
    for i in range(4):
        t.update(g, [], ts=0.1 * (i + 1))
    assert t.tracks == {}


def test_propagate_moves_box_with_scene():
    t = FaceTracker()
    g0 = _gray(seed=0)
    g1 = _shift(g0, 8, 3)
    t.update(g0, [((40, 40, 100, 100), 0.8, None)], ts=0.0)
    before = next(iter(t.tracks.values())).bbox
    t.propagate(g1, 0.1)
    after = next(iter(t.tracks.values())).bbox
    assert after[0] > before[0] and after[1] > before[1]


def test_needs_detection_for_unresolved_track():
    t = FaceTracker(min_good_quality=0.6)
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.3, None)], ts=0.0)
    assert t.needs_detection(0.1) is True


def test_resolved_track_is_suppressed_until_cooldown():
    t = FaceTracker(min_good_quality=0.6, quality_cooldown_s=1.0)
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.9, None)], ts=0.0)
    # enfría hasta el cooldown (1 s); antes de eso no hay motivo para re-detectar
    assert t.needs_detection(0.5) is False
    assert t.needs_detection(1.1) is True


def test_growth_reopens_resolved_track():
    t = FaceTracker(min_good_quality=0.6, quality_cooldown_s=10.0)
    g = _gray()
    t.update(g, [((40, 40, 80, 80), 0.9, None)], ts=0.0)
    assert t.needs_detection(0.5) is False
    # la cara se acerca: caja un 30 % más grande e IoU suficiente para emparejar
    t.update(g, [((36, 36, 84, 84), 0.9, None)], ts=0.6)
    assert t.needs_detection(0.7) is True
    assert t.tracks[next(iter(t.tracks))].area() > 0


def test_min_interval_blocks_recent_detection():
    t = FaceTracker()
    g = _gray()
    t.update(g, [((10, 10, 60, 60), 0.1, None)], ts=0.0)
    assert t.needs_detection(0.05, min_interval_s=0.5) is False
    assert t.needs_detection(0.6, min_interval_s=0.5) is True


def test_track_dataclass_helpers():
    tr = FaceTrack(track_id=1, bbox=(10, 20, 30, 60), last_det=0.0, births=0.0)
    assert tr.area() == pytest.approx(800.0)
    assert tr.center() == pytest.approx((20.0, 40.0))
