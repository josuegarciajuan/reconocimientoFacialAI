"""F2 — la misma frame manda sobre el track ID (dos cuerpos no comparten sesión)."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService, Observation


class _Store:
    def persons(self):
        return []

    def person(self, cod):
        return None

    def person_encodings(self, cod):
        return None


def _obs(*, key, bbox, ts=1000.0, cam="19"):
    return Observation(embedding=np.ones(4, dtype=np.float32), sharpness=80.0,
                       det_score=0.9, face_side=60.0, ts=ts, key=key,
                       camera_id=cam, bbox=bbox, frame_w=1920.0,
                       frame_h=1080.0)


def test_dos_cuerpos_en_el_mismo_fotograma_no_comparten_sesion():
    cfg = Config()
    cfg.identity_session_cos = 0.10
    svc = AutonomousIdentityService(_Store(), cfg, clock=lambda: 1000.0)
    a = _obs(key="evt:7:0", bbox=[0, 0, 40, 40])
    b = _obs(key="evt:7:1", bbox=[300, 200, 340, 240])
    s = svc._new_session("19:track1", 1, "19", a, 1000.0)
    # Misma clave de pista y embeddings idénticos, pero dos cuerpos a la vez en
    # el mismo fotograma: NO se unen.
    assert svc._compatible_session("19:track1", b) is None
    assert s.person is None


def test_misma_pista_con_un_solo_cuerpo_si_acumula():
    cfg = Config()
    cfg.identity_session_cos = 0.10
    svc = AutonomousIdentityService(_Store(), cfg, clock=lambda: 1000.0)
    a = _obs(key="evt:7:0", bbox=[0, 0, 40, 40], ts=1000.0)
    b = _obs(key="evt:7:0", bbox=[2, 1, 42, 41], ts=1000.1)
    svc._new_session("19:track1", 1, "19", a, 1000.0)
    assert svc._compatible_session("19:track1", b) is not None
