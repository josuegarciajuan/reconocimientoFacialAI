"""Tests del filtro previo de caras (gate) en procesa_video."""
from __future__ import annotations

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.core.config import Config  # noqa: E402
from motor.procesa_video import _gate_hay_cara  # noqa: E402


def _write_video(path, n=60, bright_at=None):
    """Vídeo de prueba; si `bright_at` (lista de índices), esos frames llevan un blob."""
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 12.0, (160, 120))
    assert vw.isOpened()
    for i in range(n):
        img = np.full((120, 160, 3), 40, np.uint8)
        if bright_at and i in bright_at:
            cv2.rectangle(img, (50, 30), (100, 90), (250, 250, 250), -1)
        vw.write(img)
    vw.release()
    return str(path)


class FakeAnalyze:
    """Sustituye a `analyze`: devuelve caras solo si el frame tiene un blob claro."""

    def __init__(self, detector):
        self.detector = detector
        self.llamadas = 0

    def __call__(self, img, det_size=(640, 640), min_score=0.5):
        self.llamadas += 1
        return self.detector(img, det_size)


def test_gate_sin_cara_devuelve_false(tmp_path, monkeypatch):
    clip = _write_video(tmp_path / "vacio.avi")
    monkeypatch.setattr("motor.procesa_video.analyze",
                        FakeAnalyze(lambda img, ds: []))
    cfg = Config()
    cfg.face_gate = True
    cap = cv2.VideoCapture(clip)
    assert _gate_hay_cara(cap, cfg, 0, None) is False
    cap.release()


def test_gate_con_cara_devuelve_true(tmp_path, monkeypatch):
    clip = _write_video(tmp_path / "con.avi", bright_at=[12, 30, 48])
    monkeypatch.setattr("motor.procesa_video.analyze",
                        FakeAnalyze(lambda img, ds: ["cara"] if img.mean() > 60 else []))
    cfg = Config()
    cfg.face_gate = True
    cap = cv2.VideoCapture(clip)
    assert _gate_hay_cara(cap, cfg, 0, None) is True
    cap.release()


def test_gate_usa_det_size_configurado(tmp_path, monkeypatch):
    clip = _write_video(tmp_path / "v.avi", bright_at=[10])
    vistos = []

    def det(img, det_size):
        vistos.append(det_size)
        return []

    monkeypatch.setattr("motor.procesa_video.analyze", FakeAnalyze(det))
    cfg = Config()
    cfg.face_gate = True
    cfg.face_gate_det_size = 512
    cfg.face_gate_samples = 2
    cap = cv2.VideoCapture(clip)
    _gate_hay_cara(cap, cfg, 0, None)
    cap.release()
    assert vistos and all(ds == (512, 512) for ds in vistos)
    assert len(vistos) == 2


def test_gate_respeta_rango_de_frames(tmp_path, monkeypatch):
    clip = _write_video(tmp_path / "v.avi", bright_at=list(range(0, 10)))
    llamadas = []

    def det(img, det_size):
        llamadas.append(1)
        return []

    monkeypatch.setattr("motor.procesa_video.analyze", FakeAnalyze(det))
    cfg = Config()
    cfg.face_gate = True
    cfg.face_gate_samples = 3
    cap = cv2.VideoCapture(clip)
    _gate_hay_cara(cap, cfg, 30, 60)
    cap.release()
    assert len(llamadas) == 3
