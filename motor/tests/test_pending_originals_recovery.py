"""Recuperación de pista pendiente con originales de la misma pista."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService, Observation


class _Store:
    def __init__(self):
        self._encs = {"P1": [np.asarray([1, 0, 0, 0], dtype=np.float32)]}

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))

    def version(self):
        return 1


def _cfg():
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_sharpness_normalize = False
    cfg.identity_min_emb_norm = 0.0
    return cfg


def _obs(i=0):
    return Observation(
        embedding=np.asarray([1, 0, 0, 0], dtype=np.float32),
        sharpness=100.0, det_score=0.95, face_side=40.0, pose=None,
        yaw=0.0, pitch=0.0, ts=90.0 + i, key=f"e1:{i}:0",
        camera_id="15", sharpness_norm=1.0, gradient=100.0, emb_norm=1.0,
        bbox=[30, 22, 50, 42], frame_w=128, frame_h=96,
        event_id="e1", generation="g1")


def test_pista_sin_persona_puede_resolverse_con_varios_originales():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    res = svc.recover_with_originals(
        [_obs(0), _obs(1)], session_key="1:15:7", local_id=1,
        camera_id="15", idempotency_key="recover-1")
    assert res["status"] in ("confirmed", "pending")
    # El contrato de confirmación de una sesión existente no se relaja.
    assert svc.hq_confirm_no_session == 0


def test_recovery_idempotente_no_realimenta():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    first = svc.recover_with_originals(
        [_obs(0)], session_key="1:15:8", local_id=1, camera_id="15",
        idempotency_key="recover-dup")
    second = svc.recover_with_originals(
        [_obs(1)], session_key="1:15:8", local_id=1, camera_id="15",
        idempotency_key="recover-dup")
    assert first["status"] != "duplicate"
    assert second["status"] == "duplicate"


def test_sin_embeddings_no_resuelve():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    res = svc.recover_with_originals(
        [Observation(embedding=None)], session_key="1:15:9",
        local_id=1, camera_id="15")
    assert res["status"] == "rejected"
    assert res["reason"] == "no_embedding"


def test_temporal_no_demostrado_rechaza_antes_de_decidir():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    res = svc.recover_with_originals(
        [_obs(0)], session_key="1:15:10", local_id=1, camera_id="15",
        idempotency_key="temporal-bad",
        meta={"temporal": "unknown"})
    assert res["status"] == "provenance_mismatch"
    assert svc.hq_confirm_no_session == 0


def test_mismo_original_pendiente_no_se_consume_dos_veces():
    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    # Atención: dos llamadas con el mismo observation.key deben ser duplicado,
    # no dos votos de consenso.
    a = svc.recover_with_originals(
        [_obs(0)], session_key="1:15:11", local_id=1, camera_id="15")
    b = svc.recover_with_originals(
        [_obs(0)], session_key="1:15:11", local_id=1, camera_id="15")
    assert a["status"] in ("pending", "confirmed")
    assert b["status"] in ("duplicate", "duplicate_original")
