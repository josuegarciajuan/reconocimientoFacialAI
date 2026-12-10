"""F1/F3 — fusión diferida: guardas, TTL, veto de silueta y auto/off."""
from __future__ import annotations

from motor.core.config import Config
from motor.core.merge_queue import MergeQueue, evaluate, incompatibility
from motor.core import combined_evidence as ce


def _cfg(**kw):
    cfg = Config()
    cfg.combined_mode = "deferred"
    cfg.combined_face_min = 0.30
    cfg.combined_defer_s = 900.0
    cfg.silueta_mode = "log"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_off_never_merges():
    ok, why = evaluate(_cfg(combined_mode="off"), {ce.TORSO: 0.9}, face=0.5)
    assert not ok and why == "combined_off"


def test_cara_bajo_ancla_no_fusiona():
    ok, why = evaluate(_cfg(), {ce.TORSO: 0.9}, face=0.20)
    assert not ok and why == "cara_bajo_ancla"


def test_sin_senal_independiente_no_fusiona():
    ok, why = evaluate(_cfg(), {ce.SIL: 0.99}, face=0.5)
    assert not ok and why == "sin_senal_independiente"


def test_silueta_nunca_suma_como_positiva():
    ok, _ = evaluate(_cfg(), {ce.SIL: 0.99, ce.TORSO: 0.9}, face=0.5)
    assert ok  # cuenta el torso, no la silueta


def test_misma_frame_no_fusiona():
    ok, why = evaluate(_cfg(), {ce.TORSO: 0.9}, face=0.5, same_frame=True)
    assert not ok and why == "misma_frame"


def test_veto_de_silueta_bloquea_fusion():
    cfg = _cfg(silueta_mode="veto_merge", silueta_veto=0.70)
    ok, why = evaluate(cfg, {ce.TORSO: 0.9}, face=0.5, sil_score=0.30)
    assert not ok and why == "silueta_veto"


def test_deferred_requiere_confirmacion_doble():
    q = MergeQueue(_cfg(), clock=lambda: 100.0)
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is False
    assert q.stats()["pending_merges"] == 1
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is True


def test_deferred_expira_por_ttl():
    now = [0.0]
    q = MergeQueue(_cfg(combined_defer_s=10.0), clock=lambda: now[0])
    q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5)
    now[0] = 11.0
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is True


def test_auto_fusiona_en_el_acto():
    q = MergeQueue(_cfg(combined_mode="auto"), clock=lambda: 0.0)
    assert q.see("A", "B", signals={ce.TORSO: 0.9}, face=0.5) is True
    assert q.stats()["pending_merges"] == 0


def test_incompatibilidad_sin_galeria_no_veta():
    class Store:
        def person(self, cod):
            return {"encodings": []}
    assert incompatibility(Store(), "A", "B", _cfg()) is None
