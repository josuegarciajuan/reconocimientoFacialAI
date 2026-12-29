"""Puerta de "faceness" por norma del embedding (docs/specs/33).

Reproduce el defecto medido en producción (mail, 2026-12-07): nucas,
coronillas, caras tapadas por un poste u OSD de fecha pasaban det_score
(0,55-0,60) y sus embeddings "vacíos" (norma 9,5-18,4 frente a 19-28 de las
caras válidas) se parecían entre sí, creando una persona-imán que mezclaba a
varias personas y duplicados de personas ya conocidas.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from motor.core.config import CALIB_CAMARA_TIPOS, CALIB_CAMARA_RANGOS, Config
from motor.core.identity_service import (
    DEFER,
    DISCARD,
    R_LOW_FACENESS,
    AutonomousIdentityService,
    Observation,
)
from motor.stream_inference_worker import _emb_norm


def _unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


class _Store:
    def persons(self):
        return []

    def person(self, cod):
        return None

    def person_encodings(self, cod):
        return None


def _svc(**kw):
    cfg = Config()
    cfg.identity_min_sharpness = 25.0
    cfg.identity_min_face_side = 40.0
    cfg.identity_min_det_score = 0.55
    for k, v in kw.items():
        setattr(cfg, k, v)
    codes = iter(["N1", "N2", "N3"])
    return AutonomousIdentityService(_Store(), cfg, clock=lambda: 1000.0,
                                     code_factory=lambda: next(codes))


def _obs(norm, det=0.6):
    return Observation(embedding=_unit(1, 0, 0), sharpness=40.0, det_score=det,
                       face_side=80.0, ts=1000.0, key="k", camera_id="17",
                       emb_norm=norm)


def test_default_threshold_matches_measurement():
    assert Config().identity_min_emb_norm == 18.5


def test_back_of_head_is_discarded_as_low_faceness():
    svc = _svc()
    d = svc.decide(_obs(13.5), local_id=1, camera_id="21")
    assert d.action == DISCARD and d.reason == R_LOW_FACENESS
    assert svc.stats()["discard_reasons"][R_LOW_FACENESS] == 1


def test_large_face_low_faceness_is_kept_as_pending():
    """Cara grande y bien detectada que cae por faceness: NO es "no cara".

    Se conserva como evidencia pendiente de mejora (antes se perdía con
    REJECTED_NON_FACE: 22 de 45 descartes del motor en producción).
    """
    svc = _svc(evidence_states_v3=True, keep_low_quality=True)
    d = svc.decide(_obs(13.5), local_id=1, camera_id="21")
    assert d.action == DEFER and d.reason == "low_faceness_pending_improvement"


def test_small_face_low_faceness_does_not_use_the_large_face_path():
    """Por debajo del lado mínimo no se aplica la conservación de cara grande."""
    svc = _svc(evidence_states_v3=True, keep_low_quality=True)
    obs = Observation(embedding=_unit(1, 0, 0), sharpness=40.0, det_score=0.6,
                      face_side=20.0, ts=1000.0, key="k", camera_id="21",
                      emb_norm=13.5)
    d = svc.decide(obs, local_id=1, camera_id="21")
    assert d.reason != "low_faceness_pending_improvement"


def test_valid_face_is_not_discarded():
    svc = _svc()
    d = svc.decide(_obs(22.0), local_id=1, camera_id="19")
    assert d.action != DISCARD


def test_unknown_norm_keeps_legacy_behaviour():
    svc = _svc()
    d = svc.decide(_obs(None), local_id=1, camera_id="19")
    assert d.action != DISCARD


def test_gate_can_be_disabled():
    svc = _svc(identity_min_emb_norm=0.0)
    d = svc.decide(_obs(5.0), local_id=1, camera_id="19")
    assert d.action != DISCARD


def test_nan_norm_is_ignored():
    svc = _svc()
    d = svc.decide(_obs(float("nan")), local_id=1, camera_id="19")
    assert d.action != DISCARD


def test_threshold_is_per_camera_calibratable():
    assert "identity_min_emb_norm" in CALIB_CAMARA_TIPOS
    lo, hi = CALIB_CAMARA_RANGOS["identity_min_emb_norm"]
    assert lo <= 18.5 <= hi


def test_worker_reads_face_emb_norm():
    assert _emb_norm(SimpleNamespace(emb_norm=17.2)) == 17.2
    assert _emb_norm(SimpleNamespace()) is None
    assert _emb_norm(SimpleNamespace(emb_norm="x")) is None
    assert _emb_norm(SimpleNamespace(emb_norm=float("nan"))) is None
