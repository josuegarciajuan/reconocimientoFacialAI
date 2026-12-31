#!/usr/bin/env python3
"""RF V4.10 — AC14: pruebas de SENSIBILIDAD.

Si se provoca un fallo (detector vacío, intercambio de pistas, ledger no
aplicado, cola llena, ventana sin cola), la comprobación positiva
correspondiente DEBE fallar. Si siguiera verde, la prueba no acredita la
propiedad.
"""
import numpy as np

from motor.core.config import Config
from motor.core.hq_history import (
    HistoryConfig,
    MainHistoryService,
    PassRequest,
)
from motor.core.identity_service import (
    AutonomousIdentityService,
    Observation,
    _Session,
)


# ---------------------------------------------------------------------------
# Detector vacío / cara fuera de ROI rompe la producción del candidato
# ---------------------------------------------------------------------------

def _req_roi():
    return PassRequest(
        request_id="r", local_id=1, camera_id="15", event_id="e1",
        session_key="1:15:7", track_id="7", first_ts=100.0, last_ts=101.0,
        frame_idx=1, frame_sha256="h", frame_bytes=10, ref_size=(96, 72),
        roi_norm=(0.05, 0.05, 0.55, 0.55), samples=())


def _img():
    return np.zeros((72, 96, 3), dtype=np.uint8)


def _elegir(analyzer):
    svc = MainHistoryService(start_worker=False,
                             cfg=HistoryConfig(enabled=True,
                                               require_geometry=True))
    # Capability declarada: la cámara de la prueba comparte encuadre sub/main.
    svc._specs["15"] = {"source_profile": "same_framing",
                        "source_kind": "native_jpeg"}
    frames = [{"ts": 100.5, "frame": _img()}]
    return svc._elegir_mejor(_req_roi(), frames, analyzer, "15")


def test_sensibilidad_positiva_con_cara_en_roi():
    face = {"bbox": [10, 10, 30, 30], "det_score": 0.9}
    hf = _elegir(lambda img: [face])
    assert hf is not None  # positiva real


def test_sensibilidad_detector_vacio_rompe_positiva():
    # Mutación: el detector no devuelve caras -> no hay candidato.
    assert _elegir(lambda img: []) is None


def test_sensibilidad_cara_fuera_de_roi_rompe_positiva():
    # Mutación: cara en otra posición -> no se asocia -> sin candidato.
    lejos = {"bbox": [70, 50, 90, 68], "det_score": 0.9}
    assert _elegir(lambda img: [lejos]) is None


def test_sensibilidad_asociacion_ambiguo_rompe_positiva():
    # Dos caras dentro de la ROI -> ambiguo -> no se produce candidato.
    a = {"bbox": [10, 10, 30, 30], "det_score": 0.9}
    b = {"bbox": [20, 12, 38, 32], "det_score": 0.9}
    assert _elegir(lambda img: [a, b]) is None


# ---------------------------------------------------------------------------
# Ledger no aplicado (fallo de persistencia) -> NO cuenta como confirmado
# ---------------------------------------------------------------------------

class _MiniStore:
    def __init__(self):
        self._e = {"P1": np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)}

    def persons(self):
        return list(self._e)

    def person(self, cod):
        return {"encodings": list(self._e.get(cod, []))}

    def person_encodings(self, cod):
        return self._e.get(cod)

    def count(self, cod):
        return len(self._e.get(cod, []))

    def version(self):
        return 1


def _cfg_svc():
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


def _obs():
    return Observation(
        embedding=np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
        sharpness=100.0, det_score=0.95, face_side=40.0, pose=None,
        yaw=None, pitch=None, ts=99.5, key="e1:2:0", camera_id="15",
        sharpness_norm=1.0, gradient=100.0, emb_norm=1.0, bbox=[30, 22, 50, 42],
        frame_w=128, frame_h=96, event_id="e1", generation="g1")


def test_sensibilidad_fallo_persistencia_no_confirma(tmp_path):
    svc = AutonomousIdentityService(
        _MiniStore(), _cfg_svc(), clock=lambda: 100.0,
        hq_ledger_path=str(tmp_path / "ledger.json"))
    s = _Session(key="1:15:7", local_id=1, camera_id="15", created=90.0,
                 last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    meta = {"temporal": "demonstrated", "temporal_reason": "ok",
            "track_key": "1:15:7", "event_ts": 99.5, "session_closed": False,
            "require_complete": True, "generation": "g1", "event_id": "e1"}
    r = svc.confirm_with_hq(_obs(), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15", meta=meta,
                            idempotency_key="op-fail")
    assert r["status"] == "confirmed"
    # Fallo del escritor único: NO se cuenta como confirmada y se libera la
    # clave para reintento (nunca éxito ficticio).
    rel = svc.release_hq_confirmation("op-fail", applied=False,
                                      reason="lock_error")
    assert rel.get("state") != "applied"
    assert svc.hq_confirm_confirmed == 0


# ---------------------------------------------------------------------------
# Cola llena -> rechazo explícito (no éxito silencioso)
# ---------------------------------------------------------------------------

def test_sensibilidad_cola_llena_rechaza():
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_frames=24, max_queue=1,
                        post_wait_max_s=0.0)
    svc = MainHistoryService(start_worker=False, cfg=cfg,
                             clock=lambda: 1000.0)
    try:
        # V4.12: con `max_queue=1` y una sola petición viva por cámara, la
        # segunda solicitud debe venir de OTRA cámara para llegar a la cola.
        svc.start([{"camera_id": "1", "local_id": 1,
                    "url": "http://b:8111/c/1"},
                   {"camera_id": "2", "local_id": 1,
                    "url": "http://b:8111/c/2"}])

        def req(rid, sk, cam="1"):
            return PassRequest(
                request_id=rid, local_id=1, camera_id=cam, event_id=rid,
                session_key=sk, track_id="7", first_ts=999.0, last_ts=1000.0,
                frame_idx=1, frame_sha256="h", frame_bytes=1,
                ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.5, 0.5), samples=())

        r1 = svc.submit(req("a", "1:1:a"))
        r2 = svc.submit(req("b", "1:2:b", cam="2"))
        assert r1["admitted"] is True
        assert r2["admitted"] is False
        assert r2["status"] == "rejected_cola_llena"
    finally:
        svc.stop()
