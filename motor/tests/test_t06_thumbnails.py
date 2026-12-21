"""V4.3/T06 (D4): miniaturas del panel generadas por el motor."""
from __future__ import annotations

import os
import stat
import time

import numpy as np

cv2 = __import__("pytest").importorskip("cv2")

from motor.core.thumbnails import ThumbnailWriter


def _frame(w=1280, h=720):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, : w // 2] = 200
    return img


def test_write_atomic_width_quality_and_path(tmp_path):
    frames = {"14": _frame(1280, 720), "15": _frame(320, 240)}
    tw = ThumbnailWriter(project_root=str(tmp_path), cameras=["14", "15"],
                         frame_provider=lambda c: frames.get(c), width=640,
                         quality=80, every_s=30, stagger_s=0.1)
    assert tw.write_camera("14", now=1000.0) is True
    target = tmp_path / "admin" / "fotos_camara" / "14.jpg"
    assert target.is_file()
    assert not os.path.exists(str(target) + ".tmp")
    data = target.read_bytes()
    assert data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[1] == 640 and img.shape[0] == 360
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode & 0o444 == 0o444  # legible por www-data
    # Una cámara ya más pequeña que el ancho no se amplía.
    assert tw.write_camera("15", now=1000.0) is True
    img15 = cv2.imread(str(tmp_path / "admin" / "fotos_camara" / "15.jpg"))
    assert img15.shape[1] == 320


def test_stagger_one_per_tick_and_every_s(tmp_path):
    cameras = [str(i) for i in range(14, 18)]
    tw = ThumbnailWriter(project_root=str(tmp_path), cameras=cameras,
                         frame_provider=lambda c: _frame(320, 240),
                         every_s=30, stagger_s=0.5)
    # Primer ciclo: como mucho una cámara por tick, todas vencidas al inicio.
    written = [tw.tick_once(now=1000.0 + i * 0.5) for i in range(4)]
    assert all(w is not None for w in written)
    assert len(set(written)) == 4
    assert tw.tick_once(now=1010.0) is None  # aún no vencen (every_s=30)
    # A los 30 s vuelve a vencer la primera.
    assert tw.tick_once(now=1031.0) == "14"


def test_camera_without_frame_skips_and_reschedules(tmp_path):
    tw = ThumbnailWriter(project_root=str(tmp_path), cameras=["14"],
                         frame_provider=lambda c: None, every_s=30)
    assert tw.tick_once(now=1000.0) is None
    assert tw.skipped_no_frame == 1
    assert tw.tick_once(now=1005.0) is None and tw.skipped_no_frame == 1
    assert tw.tick_once(now=1031.0) is None and tw.skipped_no_frame == 2


def test_stats_reports_ages(tmp_path):
    tw = ThumbnailWriter(project_root=str(tmp_path), cameras=["14"],
                         frame_provider=lambda c: _frame(320, 240),
                         every_s=30, clock=lambda: 1000.0)
    tw.write_camera("14", now=1000.0)
    st = tw.stats()
    assert st["enabled"] and st["written"] == 1 and st["width"] == 640
    assert st["age_s"]["14"] == 0.0


def test_php_fallback_and_timer_contract():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = open(os.path.join(root, "tools", "snapshots_refresh.php")).read()
    assert "RF_SNAP_FALLBACK_AGE_S" in src and "?: 300" in src
    timer = open(os.path.join(root, "deploy", "systemd",
                              "rf-snapshots.timer")).read()
    assert "OnUnitActiveSec=300" in timer
