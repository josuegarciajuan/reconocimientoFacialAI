"""Tests del volcado de fotogramas del clip — motor/tests/test_clip_frames_dump.py.

Cubre `motor/evidence_clip_writer.py::ClipWriter._dump_frames` y `cleanup()` de
las carpetas `<clip_id>/`: son la fuente del oráculo offline de pases
(`motor/audit/oraculo_pases.py`). Sin cámara ni codificador real (encoder falso).

Runner:
    motor/venv/bin/python -m pytest motor/tests/test_clip_frames_dump.py -q
"""
from __future__ import annotations

import json
import os

import cv2
import numpy as np

from motor.evidence_clip_writer import ClipJob, ClipWriter


def _jpeg(color=(0, 0, 255), side: int = 32) -> bytes:
    img = np.zeros((side, side, 3), dtype=np.uint8)
    img[:] = color
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def _job(n: int = 10) -> ClipJob:
    frames = [(i, 1000.0 + i * 0.1, _jpeg()) for i in range(n)]
    return ClipJob(clip_id="evt-1", local_id=1, camera_id="22",
                   event_id="evt-1", frames=frames, fps=10,
                   meta={"reasons": ["face"]})


def _writer(tmp_path, **kw) -> ClipWriter:
    def fake_encoder(job, tmp_path_mp4):
        with open(tmp_path_mp4, "wb") as fh:
            fh.write(b"mp4")
        return True

    return ClipWriter(str(tmp_path), encoder=fake_encoder, clock=lambda: 5_000.0, **kw)


def test_sin_frames_dump_no_escribe_carpeta(tmp_path):
    w = _writer(tmp_path, frames_dump=0)
    assert w._encode(_job()) is True
    side = json.load(open(tmp_path / "1" / "22" / "evt-1.mp4.json"))
    assert side["frame_paths"] == []
    assert not (tmp_path / "1" / "22" / "evt-1").exists()


def test_frames_dump_reparte_e_incluye_extremos(tmp_path):
    w = _writer(tmp_path, frames_dump=4, frames_quality=90)
    assert w._encode(_job(10)) is True
    folder = tmp_path / "1" / "22" / "evt-1"
    files = sorted(p.name for p in folder.iterdir())
    assert len(files) == 4
    # extremos presentes: primer frame (000000) y último (000009)
    assert files[0].startswith("000000_")
    assert files[-1].startswith("000009_")
    side = json.load(open(tmp_path / "1" / "22" / "evt-1.mp4.json"))
    assert len(side["frame_paths"]) == 4
    assert side["frame_ts"][0] == 1000.0
    assert w.frames_written == 4
    assert w.stats()["frames_dump"] == 4


def test_frames_dump_no_excede_los_frames_disponibles(tmp_path):
    w = _writer(tmp_path, frames_dump=50)
    assert w._encode(_job(3)) is True
    folder = tmp_path / "1" / "22" / "evt-1"
    assert len(list(folder.iterdir())) == 3


def test_cleanup_borra_carpeta_de_frames_con_el_clip(tmp_path):
    import time

    w = _writer(tmp_path, frames_dump=3, retention_days=0.0)
    assert w._encode(_job(5)) is True
    folder = tmp_path / "1" / "22" / "evt-1"
    assert folder.is_dir()
    w.cleanup(now=time.time() + 60.0)
    assert not folder.exists()


def test_cleanup_borra_carpetas_huerfanas(tmp_path):
    w = _writer(tmp_path, frames_dump=3, retention_days=1.0)
    orphan = tmp_path / "1" / "22" / "viejo"
    orphan.mkdir(parents=True)
    (orphan / "000000_1.jpg").write_bytes(b"x")
    os.utime(orphan, (0, 0))  # muy antiguo
    w.cleanup(now=10_000_000.0)
    assert not orphan.exists()
