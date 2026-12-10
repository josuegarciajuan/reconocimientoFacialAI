"""F3 — veto de silueta: solo bloquea fusiones, nunca confirma identidad."""
from __future__ import annotations

from motor.core.config import Config
from motor.core.merge_queue import evaluate
from motor.core import combined_evidence as ce


def _cfg(**kw):
    cfg = Config()
    cfg.combined_mode = "deferred"
    cfg.silueta_mode = "veto_merge"
    cfg.silueta_veto = 0.70
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_veto_bloquea_fusion_con_silueta_baja():
    ok, why = evaluate(_cfg(), {ce.TORSO: 0.9}, face=0.5, sil_score=0.20)
    assert not ok and why == "silueta_veto"


def test_veto_no_bloquea_si_silueta_alta():
    ok, why = evaluate(_cfg(), {ce.TORSO: 0.9}, face=0.5, sil_score=0.95)
    assert ok and why == "ok"


def test_modo_log_ignora_la_silueta():
    ok, why = evaluate(_cfg(silueta_mode="log"), {ce.TORSO: 0.9},
                       face=0.5, sil_score=0.10)
    assert ok and why == "ok"


def test_silueta_off_no_veta():
    ok, why = evaluate(_cfg(silueta_mode="off"), {ce.TORSO: 0.9},
                       face=0.5, sil_score=0.10)
    assert ok and why == "ok"
