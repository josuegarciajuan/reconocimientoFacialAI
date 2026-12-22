#!/usr/bin/env python3
"""RF V4.10 — D09/D14: confirmación durable POSITIVA e idempotencia tras reinicio.

Cierra la tautología de V4.9 (`confirmed >= 1 or rejected >= 0`): aquí se exige
una confirmación REAL y persistida del escritor único (ledger durable) y se
comprueba que un reinicio del servicio NO duplica la incorporación.

Componentes REALES: AutonomousIdentityService + ledger JSON real en disco +
store en memoria. La publicación de evidencia (file_publisher/readback) se
cubre en test_v49 (readback) y en la verificación de producción.
"""
import json
import time

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import (
    REINFORCE,
    AutonomousIdentityService,
    Observation,
    _Session,
)


class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32)
                      for k, v in encs.items()}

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
    cfg.hq_history_clock_tol_s = 0.9
    return cfg


def _svc(store, ledger_path):
    return AutonomousIdentityService(
        store, _cfg(), clock=lambda: 100.0,
        hq_ledger_path=str(ledger_path))


def _session(key="1:15:7", person="P1"):
    s = _Session(key=key, local_id=1, camera_id="15", created=90.0,
                 last=99.0, event_id="e1", generation="g1")
    s.person = person
    return s


def _obs(vec=(1, 0, 0, 0), ts=979.5):
    v = np.asarray(vec, dtype=np.float32)
    return Observation(
        embedding=v, sharpness=100.0, det_score=0.95, face_side=40.0,
        pose=None, yaw=None, pitch=None, ts=ts, key="e1:2000001:0",
        camera_id="15", sharpness_norm=1.0, gradient=100.0, emb_norm=1.0,
        bbox=[30, 22, 50, 42], frame_w=128, frame_h=96, event_id="e1",
        generation="g1")


def _applied(ledger_path):
    """Claves aplicadas del ledger o {} si aún no existe (rechazo temprano)."""
    try:
        return json.loads(ledger_path.read_text()).get("applied", {})
    except FileNotFoundError:
        return {}


def _meta(temporal="demonstrated"):
    return {"temporal": temporal, "temporal_reason": "ok",
            "track_key": "1:15:7", "event_ts": 979.5,
            "session_closed": False, "require_complete": True,
            "generation": "g1", "event_id": "e1"}


def test_confirmacion_durable_positiva_y_reinicio_idempotente(tmp_path):
    store = _MiniStore({"P1": [[1.0, 0.0, 0.0, 0.0]]})
    ledger = tmp_path / "ledger.json"
    svc = _svc(store, ledger)
    svc._sessions["1:15:7"] = [_session()]

    r = svc.confirm_with_hq(_obs(), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15", meta=_meta(),
                            idempotency_key="op-1")
    assert r["status"] == "confirmed"
    assert r["decision"] is not None and r["decision"].action == REINFORCE
    # Antes del escritor no se cuenta como confirmada (no hay éxito ficticio).
    assert svc.hq_confirm_confirmed == 0

    rel = svc.release_hq_confirmation("op-1", applied=True, reason="applied")
    assert rel.get("state") == "applied"
    assert svc.hq_confirm_confirmed == 1
    data = json.loads(ledger.read_text())
    assert "op-1" in data["applied"]
    assert "op-1" not in data["pending"]

    # Reinicio: nuevo servicio con el MISMO ledger -> la clave ya durable no se
    # vuelve a aplicar ni a contar.
    svc2 = _svc(store, ledger)
    svc2._sessions["1:15:7"] = [_session()]
    assert svc2.hq_confirm_confirmed == 0
    r2 = svc2.confirm_with_hq(_obs(), session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15", meta=_meta(),
                              idempotency_key="op-1")
    assert r2["status"] == "duplicate"
    assert svc2.hq_confirm_confirmed == 0
    assert svc2.hq_confirm_duplicates >= 1
    data2 = json.loads(ledger.read_text())
    assert "op-1" in data2["applied"]


def test_rechazo_sin_sesion_no_muta(tmp_path):
    store = _MiniStore({"P1": [[1.0, 0.0, 0.0, 0.0]]})
    ledger = tmp_path / "ledger.json"
    svc = _svc(store, ledger)
    r = svc.confirm_with_hq(_obs(), session_key="no-existe", event_id="e1",
                            local_id=1, camera_id="15", meta=_meta(),
                            idempotency_key="op-x")
    assert r["status"] == "no_session"
    assert svc.hq_confirm_confirmed == 0
    assert "op-x" not in _applied(ledger)


def test_rechazo_temporal_no_demostrada(tmp_path):
    store = _MiniStore({"P1": [[1.0, 0.0, 0.0, 0.0]]})
    ledger = tmp_path / "ledger.json"
    svc = _svc(store, ledger)
    svc._sessions["1:15:7"] = [_session()]
    r = svc.confirm_with_hq(_obs(), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15",
                            meta=_meta(temporal="unknown"),
                            idempotency_key="op-t")
    assert r["status"] == "provenance_mismatch"
    assert svc.hq_confirm_temporal_rejected >= 1
    assert svc.hq_confirm_confirmed == 0
    assert "op-t" not in _applied(ledger)


def test_rechazo_embedding_bajo_umbral(tmp_path):
    store = _MiniStore({"P1": [[1.0, 0.0, 0.0, 0.0]]})
    ledger = tmp_path / "ledger.json"
    svc = _svc(store, ledger)
    svc._sessions["1:15:7"] = [_session()]
    r = svc.confirm_with_hq(_obs(vec=(0, 1, 0, 0)), session_key="1:15:7",
                            event_id="e1", local_id=1, camera_id="15",
                            meta=_meta(), idempotency_key="op-low")
    assert r["status"] == "rejected"
    assert svc.hq_confirm_confirmed == 0
    assert "op-low" not in _applied(ledger)


def test_rechazo_ambiguedad_dos_personas_misma_pista(tmp_path):
    store = _MiniStore({"P1": [[1.0, 0.0, 0.0, 0.0]],
                        "P2": [[0.0, 1.0, 0.0, 0.0]]})
    ledger = tmp_path / "ledger.json"
    svc = _svc(store, ledger)
    svc._sessions["1:15:7"] = [_session(person="P1"),
                               _session(person="P2")]
    r = svc.confirm_with_hq(_obs(), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15", meta=_meta(),
                            idempotency_key="op-amb")
    assert r["status"] == "rejected"
    assert svc.hq_confirm_ambiguous >= 1
    assert svc.hq_confirm_confirmed == 0
    assert "op-amb" not in _applied(ledger)
