"""Selección de material de rescate: diverse, no los cuatro primeros."""
from __future__ import annotations

import numpy as np

from motor.core.rescue_policy import select_material_diverse, MAX_FRAMES


def _frame(n, ts, size=16):
    img = np.zeros((size, size, 3), dtype=np.uint8)
    kps = np.zeros((5, 2), dtype=np.float32)
    return (img, kps, float(ts))


def test_quinto_mejor_sustituye_a_uno_flojo():
    frames = [_frame(i, float(i), size=16) for i in range(4)]
    frames.append(_frame(5, 10.0, size=64))
    chosen = select_material_diverse(frames, max_frames=MAX_FRAMES)
    assert len(chosen) == MAX_FRAMES
    assert any(c[0].shape[0] == 64 for c in chosen)


def test_diversidad_temporal_y_orden_estable():
    frames = [_frame(i, float(i) * 0.01, size=32) for i in range(5)]
    chosen = select_material_diverse(frames, max_frames=4)
    times = [c[2] for c in chosen]
    assert times == sorted(times)
    assert len(times) == 4


def test_limite_y_material_insuficiente():
    frames = [_frame(0, 1.0), _frame(1, 2.0)]
    assert select_material_diverse(frames, max_frames=4) == frames
    assert len(select_material_diverse(frames, max_frames=1)) == 1
