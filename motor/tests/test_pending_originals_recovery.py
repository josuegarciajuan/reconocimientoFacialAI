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


def _defer_decider(votes):
    import dataclasses
    from types import SimpleNamespace

    def _decide(obs, **_kw):
        votes.append(getattr(obs, "original_id", "") or obs.key)
        return SimpleNamespace(action="defer", person=None, reason="pending")
    return _decide


def test_mismo_original_con_claves_de_transporte_distintas_cuenta_una_vez():
    import dataclasses

    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    votes = []
    svc.decide = _defer_decider(votes)
    o1 = dataclasses.replace(_obs(0), original_id="sha256:same")
    o2 = dataclasses.replace(_obs(0), key="e1:2000000:0",
                             original_id="sha256:same")
    a = svc.recover_with_originals(
        [o1], session_key="1:15:20", local_id=1, camera_id="15")
    b = svc.recover_with_originals(
        [o2], session_key="1:15:20", local_id=1, camera_id="15")
    assert len(votes) == 1
    assert a["status"] == "pending"
    assert b["status"] == "duplicate_original"


def test_lote_nuevo_continua_con_miembros_no_consumidos():
    import dataclasses

    svc = AutonomousIdentityService(_Store(), _cfg(), clock=lambda: 100.0)
    votes = []
    svc.decide = _defer_decider(votes)
    a = dataclasses.replace(_obs(0), original_id="orig-a")
    b = dataclasses.replace(_obs(1), original_id="orig-b")
    first = svc.recover_with_originals(
        [a], session_key="1:15:21", local_id=1, camera_id="15")
    assert first["status"] == "pending"
    res = svc.recover_with_originals(
        [a, b], session_key="1:15:21", local_id=1, camera_id="15")
    # El consumido no se reelige; el miembro nuevo sí se evalúa.
    assert votes == ["orig-a", "orig-b"]
    assert res["status"] == "pending"
    assert res["observations"] == 1


def test_originales_consumidos_sobreviven_reinicio(tmp_path):
    import dataclasses

    cfg = _cfg()
    ledger = str(tmp_path / "ledger.json")
    svc1 = AutonomousIdentityService(
        _Store(), cfg, clock=lambda: 100.0, hq_ledger_path=ledger)
    votes1 = []
    svc1.decide = _defer_decider(votes1)
    svc1.recover_with_originals(
        [dataclasses.replace(_obs(0), original_id="orig-persist")],
        session_key="1:15:22", local_id=1, camera_id="15",
        idempotency_key="lote-22")
    assert len(votes1) == 1

    svc2 = AutonomousIdentityService(
        _Store(), cfg, clock=lambda: 100.0, hq_ledger_path=ledger)
    votes2 = []
    svc2.decide = _defer_decider(votes2)
    obs = dataclasses.replace(_obs(0), original_id="orig-persist")
    otro = svc2.recover_with_originals(
        [obs], session_key="1:15:23", local_id=1, camera_id="15")
    assert otro["status"] == "duplicate_original"
    assert votes2 == []
    # El MISMO lote puede reevaluar tras reinicio (sesiones en memoria fueron
    # perdidas); no es doble conteo sobre la misma sesión.
    mismo = svc2.recover_with_originals(
        [obs], session_key="1:15:22", local_id=1, camera_id="15",
        idempotency_key="lote-22")
    assert len(votes2) == 1
    assert mismo["status"] == "pending"
