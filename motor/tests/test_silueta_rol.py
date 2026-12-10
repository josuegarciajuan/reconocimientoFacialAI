"""F1 — la silueta no confirma, no vota y nunca inventa disponibilidad."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.fusion import CascadeContext, decide_situational
from motor.core.matching import LayerScore
from motor.core.stream_cascade import StreamCascade


def _cfg(**kw):
    cfg = Config()
    cfg.silueta_mode = "log"
    cfg.silueta_enabled = True
    cfg.silueta_confirm_enabled = False
    cfg.torso_enabled = False
    cfg.min_layer_conf = 0.3
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _face(score=0.40, conf=0.8):
    return LayerScore(score=score, confidence=conf, available=True)


def test_silhouette_cannot_confirm_low_band():
    cfg = _cfg()
    ctx = CascadeContext(silueta=lambda cod: LayerScore(
        score=0.99, confidence=0.99, available=True))
    res = decide_situational({"A": 0.40, "B": 0.0}, ctx, cfg, _face(),
                             situation=None)
    assert res.verdict == "new"


def test_silhouette_cannot_confirm_gray_band():
    cfg = _cfg()
    ctx = CascadeContext(silueta=lambda cod: LayerScore(
        score=0.99, confidence=0.99, available=True))
    res = decide_situational({"A": 0.50, "B": 0.0}, ctx, cfg, _face(0.50),
                             situation=None)
    assert res.verdict == "uncertain"


def test_silhouette_provider_does_not_fabricate_availability():
    class Store:
        def person(self, cod):
            return {"sil": []}

    cfg = _cfg()
    sc = StreamCascade(Store(), cfg, "/tmp")
    ls = sc._silueta_provider(np.ones(8, dtype=np.float32))("X")
    assert ls.available is False


def test_silhouette_off_disables_layer():
    cfg = _cfg(silueta_mode="off", silueta_enabled=False)
    ctx = CascadeContext(silueta=lambda cod: LayerScore(
        score=0.99, confidence=0.99, available=True))
    res = decide_situational({"A": 0.40}, ctx, cfg, _face(),
                             situation=None)
    assert res.verdict == "new"
    assert "silueta" not in res.layer_scores
