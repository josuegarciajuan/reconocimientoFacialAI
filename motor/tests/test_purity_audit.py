"""F1 — auditor de pureza y cuarentena de galerías contaminadas."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.gallery_health import purity, purity_report, purity_suspect
from motor.core.store import FaceStore


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def _store(tmp_path):
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    return store


def test_gallery_contaminada_se_marca(tmp_path):
    store = _store(tmp_path)
    e1 = _unit([1, 0, 0, 0])
    e2 = _unit([0, 1, 0, 0])
    # A mezcla una cara propia y otra que es B.
    store.add("A", [e1, e2], [90.0, 90.0], ["f", "f"])
    store.add("B", [e2, e2], [90.0, 90.0], ["f", "f"])
    p = purity(store, "A")
    assert p["p5"] < p["nearest_cos"]
    cfg = Config()
    cfg.purity_p5 = 0.20
    rows = purity_report(store, cfg)
    assert any(r["cod"] == "A" for r in rows)
    assert purity_suspect(store, "A", 0.20) is True


def test_gallery_limpia_no_se_marca(tmp_path):
    store = _store(tmp_path)
    e1 = _unit([1, 0, 0, 0])
    e1b = _unit([0.98, 0.1, 0.0, 0.0])
    e2 = _unit([0, 1, 0, 0])
    store.add("A", [e1, e1b], [90.0, 90.0], ["f", "f"])
    store.add("B", [e2, e2], [90.0, 90.0], ["f", "f"])
    assert purity_suspect(store, "A", 0.20) is False
