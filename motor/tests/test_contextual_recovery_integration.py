"""Integración de ropa en el worker: ndarray real, anclas verificables y vetos."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.stream_inference_worker import InferenceWorker


def _descriptor():
    hist = np.zeros(96, dtype=np.float32)
    hist[10] = 1.0
    grid = np.full(48, 0.5, dtype=np.float32)
    return np.concatenate([hist, grid])


class _Store:
    def __init__(self, app):
        self._app = app

    def persons(self):
        return list(self._app)

    def person_appearance(self, cod):
        return self._app.get(cod)


def _worker(app, mode="shadow"):
    cfg = Config()
    cfg.contextual_corroboration_mode = mode
    w = object.__new__(InferenceWorker)
    w.cfg = cfg
    w.store = _Store(app)
    w._tls = SimpleNamespace()
    return w


def _obs(descriptor, *, key="evt:1:0"):
    return SimpleNamespace(
        torso=descriptor, bbox=[100, 80, 160, 150], frame_w=640.0,
        frame_h=480.0, face_side=70.0, key=key)


def _decision(score=0.50, second=0.10):
    return SimpleNamespace(score=score, second=second)


def test_ndarray_real_no_rompe_y_corrobora_con_ancla_verificable():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:24:1:0.6000"]}}
    w = _worker(app)
    out = w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24")
    assert out is not None
    assert out["decision"] == "corroborado_contextual"
    assert out["may_create_identity"] is False
    assert out["may_elevate_embedding"] is False
    assert w.contextual_decisions["corroborado_contextual"] == 1


def test_ancla_sin_procedencia_no_se_inventa():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:1"]}}
    w = _worker(app)
    out = w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24")
    assert out is not None
    assert out["decision"] == "sin_senal"
    assert out["reason"] == "sin_ancla_con_procedencia"


def test_ancla_de_otra_camara_no_corrobora():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:15:1:0.9000"]}}
    w = _worker(app)
    out = w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24")
    assert out is not None
    assert out["decision"] != "corroborado_contextual"


def test_ancla_con_score_de_admision_debil_no_es_segura():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:24:1:0.5000"]}}
    w = _worker(app)
    out = w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24")
    assert out is not None
    assert out["decision"] != "corroborado_contextual"


def test_otra_cara_simultanea_separada_emite_veto():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:24:1:0.6000"]}}
    w = _worker(app)
    # Otra detección en el MISMO fotograma, claramente separada.
    w._tls.frame_faces = [
        SimpleNamespace(bbox=(100, 80, 160, 150)),
        SimpleNamespace(bbox=(520, 80, 580, 150)),
    ]
    out = w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24")
    assert out is not None
    assert out["decision"] == "veto"
    assert "cuerpos_simultaneos_separados" in (out.get("vetoes") or [])


def test_modo_off_no_ejecuta_ropa():
    d = _descriptor()
    app = {"P1": {"desc": [d], "ts": [900.0], "src": ["stream:24:1:0.6000"]}}
    w = _worker(app, mode="off")
    assert w._contextual_corroboration(
        _obs(d), _decision(), "P1", 1000.0, "24") is None
