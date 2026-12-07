"""F3: ciclo de vida de identidad por pase — motor/tests/test_pase_tentativo.py.

Cubre que un pase SIN match claro no se pierde (política "tentative"), que las
sesiones caducan con `tick()` sin necesidad de otra cara, que `flush()` cierra
todo al parar y que los candidatos se serializan/restauran entre reinicios.
"""
from __future__ import annotations


import numpy as np

from motor.core.identity_service import (
    PROVISIONAL,
    AutonomousIdentityService,
    Observation,
)


class _Store:
    def persons(self):
        return []

    def person(self, cod):
        return {}

    def person_encodings(self, cod):
        return None


def _cfg(**kw):
    from motor.core.config import Config

    base = dict(
        identity_min_sharpness=0.0, identity_min_face_side=0.0,
        identity_min_det_score=0.0, identity_match_min_side=0.0,
        identity_session_min_obs=2, identity_session_ttl_s=60.0,
        identity_session_resolve=True, identity_session_resolve_min_side=0.0,
        identity_session_cos=0.0, identity_late_birth_policy="tentative",
        identity_session_crops=3, identity_excellent_sharpness=999.0,
        identity_pose_gate=False, identity_score_mode="centroid",
        centroid_match_threshold=0.99, centroid_margin=0.05,
        centroid_secure_threshold=0.99, centroid_gray_low=0.25,
        centroid_gray_high=0.99, centroid_new_low_floor=0.20,
        centroid_admission_cosine=0.40, identity_candidate_cos=0.45,
        identity_candidate_min_obs=2, identity_candidate_min_span_s=1.0,
        identity_candidate_ttl_s=900.0, identity_candidate_max=256,
        identity_confirm_after_s=900.0, identity_track_iou=0.3,
        zones_enabled=False, identity_publish_margin=0.10,
    )
    base.update(kw)
    cfg = Config()
    for k, v in base.items():
        try:
            setattr(cfg, k, v)
        except Exception:  # noqa: BLE001
            pass
    return cfg


def _obs(vec, ts, key="e:1:0", sharp=50.0, side=80.0):
    v = np.asarray(vec, dtype=np.float32)
    v /= np.linalg.norm(v)
    return Observation(embedding=v, sharpness=sharp, det_score=0.9,
                       face_side=side, ts=ts, key=key, camera_id="22",
                       crop=b"jpg")


def test_politica_tentativa_no_pierde_el_pase():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    o = _obs([1.0, 0.0, 0.0], 100.0)
    d = svc.decide(o, local_id=1, camera_id="22", session_key="1:22:7")
    assert d.action != PROVISIONAL  # todavía acumulando
    # Caduca por tiempo (sin otra cara): tick debe resolverla.
    svc.clock = lambda: 500.0
    assert svc.tick() >= 1
    pend = svc.take_pending()
    assert pend and any(p.action == PROVISIONAL for p in pend)
    assert any(p.reason == "late_new_tentative" for p in pend)
    assert svc.provisional_tentative >= 1


def test_flush_cierra_todas_las_sesiones():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    svc.decide(_obs([1.0, 0.0, 0.0], 100.0), local_id=1, camera_id="22",
               session_key="1:22:1")
    svc.decide(_obs([0.0, 1.0, 0.0], 100.0), local_id=1, camera_id="23",
               session_key="1:23:2")
    assert svc.stats()["sessions_active"] == 2
    assert svc.flush() >= 1 or len(svc.pending) >= 1
    assert svc.stats()["sessions_active"] == 0


def test_candidatos_sobreviven_al_reinicio():
    svc = AutonomousIdentityService(_Store(), _cfg(identity_late_birth_policy="confirmed"),
                                    clock=lambda: 100.0)
    svc.decide(_obs([1.0, 0.0, 0.0], 100.0), local_id=1, camera_id="22",
               session_key="1:22:9")
    svc.clock = lambda: 500.0
    svc.tick()
    assert svc.stats()["candidates_active"] >= 1
    data = svc.candidates_to_dict()
    svc2 = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 600.0)
    assert svc2.load_candidates(data) >= 1
    assert svc2.stats()["candidates_active"] >= 1
    # datos corruptos no rompen
    assert svc2.load_candidates({"candidates": [{"key": "x"}]}) == 0
