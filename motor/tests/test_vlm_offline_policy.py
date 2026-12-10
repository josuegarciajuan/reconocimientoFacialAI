"""F4 — VLM offline: sin flag no cambia nada; solo 'misma' segura fusiona."""
from __future__ import annotations

from motor.core.config import Config
from motor.core.vlm_offline import decide


def _cfg(**kw):
    cfg = Config()
    cfg.vlm_offline_merge = True
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _cmp(verdict, conf):
    return lambda a, b: {"verdict": verdict, "confidence": conf}


def test_off_no_hace_nada():
    cfg = Config()
    cfg.vlm_offline_merge = False
    r = decide(cfg, _cmp("same", 0.99), "a.jpg", "b.jpg")
    assert r["merge"] is False and r["reason"] == "off"


def test_same_segura_fusiona():
    r = decide(_cfg(), _cmp("same", 0.97), "a.jpg", "b.jpg")
    assert r["merge"] is True


def test_same_poco_segura_no_fusiona():
    r = decide(_cfg(), _cmp("same", 0.70), "a.jpg", "b.jpg")
    assert r["merge"] is False


def test_distinta_no_fusiona():
    r = decide(_cfg(), _cmp("different", 0.99), "a.jpg", "b.jpg")
    assert r["merge"] is False


def test_misma_frame_nunca_fusiona():
    r = decide(_cfg(), _cmp("same", 0.99), "a.jpg", "b.jpg", same_frame=True)
    assert r["merge"] is False and r["reason"] == "misma_frame"


def test_vlm_caido_no_fusiona():
    def _boom(a, b):
        raise RuntimeError("ollama caído")
    r = decide(_cfg(), _boom, "a.jpg", "b.jpg")
    assert r["merge"] is False and r["reason"] == "vlm_error"
