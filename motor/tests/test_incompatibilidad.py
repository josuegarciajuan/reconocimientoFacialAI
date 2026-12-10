"""F1 — contradicción de caras buenas: no se fusionan personas distintas."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.merge_queue import MergeQueue, incompatibility
from motor.core.store import FaceStore
from motor.core import combined_evidence as ce


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def _store(tmp_path):
    return FaceStore(str(tmp_path / "face_enc_v2"))


def test_dos_caras_buenas_incompatibles_vetan(tmp_path):
    store = _store(tmp_path)
    e1 = _unit([1, 0, 0, 0])
    e2 = _unit([0, 1, 0, 0])
    store.add("A", [e1, e1], [90.0, 90.0], ["f", "f"])
    store.add("B", [e2, e2], [90.0, 90.0], ["f", "f"])
    cfg = Config()
    cfg.combined_face_min = 0.30
    assert incompatibility(store, "A", "B", cfg)


def test_una_sola_plantilla_no_veta(tmp_path):
    store = _store(tmp_path)
    e1 = _unit([1, 0, 0, 0])
    e2 = _unit([0, 1, 0, 0])
    store.add("A", [e1], [90.0], ["f"])
    store.add("B", [e2], [90.0], ["f"])
    cfg = Config()
    assert incompatibility(store, "A", "B", cfg) is None


def test_caras_compatibles_no_vetan(tmp_path):
    store = _store(tmp_path)
    e1 = _unit([1, 0, 0, 0])
    e1b = _unit([0.99, 0.1, 0, 0])
    store.add("A", [e1, e1b], [90.0, 90.0], ["f", "f"])
    store.add("B", [e1, e1b], [90.0, 90.0], ["f", "f"])
    cfg = Config()
    cfg.combined_face_min = 0.30
    assert incompatibility(store, "A", "B", cfg) is None


def test_cola_respeta_la_incompatibilidad():
    cfg = Config()
    cfg.combined_mode = "deferred"
    q = MergeQueue(cfg, clock=lambda: 0.0)
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5,
                 incompatible=True) is False
