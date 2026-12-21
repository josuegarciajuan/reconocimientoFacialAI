"""RF V4.5 — pruebas de integracion/reproduccion de defectos D01-D08.

Archivo NUEVO (F01). Cada prueba reproduce el comportamiento defectuoso
documentado por la auditoria independiente; tras las correcciones deben pasar
(GREEN). Material sintetico, sin datos personales.
"""
from __future__ import annotations

import collections
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.identity_service import (
    AutonomousIdentityService, Observation, _Session)


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(a))
    return a / n if n > 0 else a


class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32)
                      for k, v in encs.items()}
        self._ver = 1

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))

    def version(self):
        return self._ver


def _obs(vec, side=80.0, sharp=200.0, det=1.0, ts=100.0, key="k",
         camera_id="", event_id="", generation=""):
    return Observation(embedding=_unit(vec), sharpness=float(sharp),
                       det_score=float(det), face_side=float(side),
                       ts=float(ts), key=str(key), pose="frontal",
                       camera_id=camera_id, event_id=event_id,
                       generation=generation)


def _real_worker(cfg=None, tmp_path=None):
    """Worker construido con su propio __init__ (no __new__ + atributos)."""
    from motor.stream_inference_worker import InferenceWorker
    cfg = cfg or Config()
    w = InferenceWorker(
        broker=None, supervisor=None, buffer_for=lambda *a: None,
        release=lambda *a: None, store=None, cfg=cfg, sink=None,
        review_root=str(tmp_path) if tmp_path else None, local_id=1,
        generation="g1",
    )
    return w


# ===========================================================================
# D01 — colision de registros (_hq_identity_pending vs _hq_media_pending)
# ===========================================================================

def test_D01_registros_hq_independientes(tmp_path, monkeypatch):
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w = _real_worker(cfg, tmp_path)
    # Dos registros DISTINTOS e independientes en el constructor real.
    assert hasattr(w, "_hq_identity_pending")
    assert hasattr(w, "_hq_media_pending")
    assert w._hq_identity_pending is not w._hq_media_pending
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    # Espera HQ admitida (contrato de identidad: session_key -> plazo).
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    # Publicacion fotografica HQ (contrato de media: foto_id -> rec).
    w._hq_media_pending["foto1"] = {
        "local_id": 1, "camera_id": "15", "ts": 1000.0,
        "session_key": "1:15:7", "person": "P1", "foto_id": "foto1",
        "created": 1000.0,
    }
    assert "1:15:7" in w._hq_identity_pending
    assert "foto1" in w._hq_media_pending
    # Flush de media (sin frames -> vencida) NO toca la espera de identidad.
    w._flush_stream_hq(force=True)
    assert "1:15:7" in w._hq_identity_pending
    assert "foto1" not in w._hq_media_pending
    # Poda de identidad (vencimiento) NO borra el registro de media nuevo.
    w._hq_media_pending["foto2"] = {
        "local_id": 1, "camera_id": "15", "ts": 1001.0,
        "session_key": "1:15:8", "person": "P2", "foto_id": "foto2",
        "created": 1001.0,
    }
    w._hq_prune_pending(now=2000.0)
    assert "1:15:7" not in w._hq_identity_pending
    assert "foto2" in w._hq_media_pending
    # Cada vencimiento deja resultado terminal contabilizado.
    assert int(w._hq_identity_terminal.get("expired", 0)) >= 1


# ===========================================================================
# D02 — confirmacion prematura (antes de persistir)
# ===========================================================================

def _svc_session(vec=None):
    v = _unit(vec if vec is not None else [1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(store, Config(), clock=lambda: 100.0)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    return svc, s, v


def test_D02_fallo_escritor_permite_reintento():
    svc, s, v = _svc_session()
    o = _obs(v, side=120.0, sharp=300.0, key="hq1", event_id="e1",
             generation="g1")
    r1 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             local_id=1, camera_id="15",
                             idempotency_key="e1:5:1:15:7")
    assert r1["status"] == "confirmed"
    # NO se ha confirmado ni mutado nada hasta que el escritor aplique.
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 0
    # Fallo REAL del escritor: se libera la clave.
    rel = svc.release_hq_confirmation("e1:5:1:15:7", applied=False,
                                      reason="sink_error")
    assert rel["state"] == "released"
    # Reintento de la MISMA operacion: debe reevaluarse, NO "duplicate".
    r2 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             local_id=1, camera_id="15",
                             idempotency_key="e1:5:1:15:7")
    assert r2["status"] == "confirmed"
    # Ahora si aplica el escritor -> confirmacion durable unica.
    rel2 = svc.release_hq_confirmation("e1:5:1:15:7", applied=True)
    assert rel2["state"] == "applied"
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 1
    # Repeticion posterior del mismo pase -> duplicate.
    r3 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             local_id=1, camera_id="15",
                             idempotency_key="e1:5:1:15:7")
    assert r3["status"] == "duplicate"


# ===========================================================================
# D03 — procedencia incorrecta
# ===========================================================================

@pytest.mark.parametrize("caso,kw", [
    ("local_distinto", {"local_id": 2, "camera_id": "15"}),
    ("camara_distinta", {"local_id": 1, "camera_id": "16"}),
    ("evento_distinto", {"local_id": 1, "camera_id": "15",
                          "event_id": "OTRO"}),
    ("generacion_distinta", {"local_id": 1, "camera_id": "15",
                              "meta": {"generation": "otra"}}),
    ("pista_distinta", {"local_id": 1, "camera_id": "15",
                         "meta": {"track_key": "1:15:999"}}),
    ("sesion_cerrada", {"local_id": 1, "camera_id": "15",
                         "meta": {"session_closed": True}}),
    ("fecha_incompatible", {"local_id": 1, "camera_id": "15",
                             "meta": {"event_ts": 5000.0}}),
    ("contexto_incompleto", {"local_id": 1, "camera_id": "15",
                              "meta": {"require_complete": True,
                                       "event_id": "e1"}}),
])
def test_D03_procedencia_incorrecta_no_modifica(caso, kw):
    # Para "contexto_incompleto" forzamos un session_key vacio aparte.
    svc, s, v = _svc_session()
    before = {c: len(svc.store.person_encodings(c))
              for c in svc.store.persons()}
    o = _obs(v, side=120.0, sharp=300.0, key="hq1", event_id="e1",
             generation="g1")
    if caso == "contexto_incompleto":
        res = svc.confirm_with_hq(o, session_key="",
                                  idempotency_key="k-ctx")
        assert res["status"] in ("provenance_mismatch", "no_session")
    else:
        res = svc.confirm_with_hq(o, session_key="1:15:7",
                                  idempotency_key=f"k-{caso}", **kw)
        assert res["status"] == "provenance_mismatch", (caso, res)
        assert res.get("decision") is None
    assert s.person == "P1"
    after = {c: len(svc.store.person_encodings(c))
             for c in svc.store.persons()}
    assert after == before


# ===========================================================================
# D04 — geometria desconocida con una sola deteccion
# ===========================================================================

def test_D04_geometria_desconocida_no_confirma(tmp_path):
    w = _real_worker(Config(), tmp_path)
    face = SimpleNamespace(bbox=(1000, 600, 1100, 700))
    img = SimpleNamespace(shape=(1520, 2688, 3))
    # 704x576 -> 2688x1520: aspecto distinto sin content_rect.
    ctx = {"ref_size": [704, 576], "bbox": [100, 100, 160, 160]}
    assert w._hq_face_region_hit(face, ctx, img) is None
    # UNA sola deteccion NO basta si la geometria no es demostrable.
    assert w._select_hq_face([face], ctx, img) is None


# ===========================================================================
# D05 — apoyos repetidos en fusiones
# ===========================================================================

def _emb_row(vec, side=80.0, cam="15", pose="frontal", ts=None):
    import base64
    raw = np.asarray(vec, dtype=np.float32).tobytes()
    return {"ts": ts if ts is not None else time.time(), "side": side,
            "camera_id": cam, "pose": pose,
            "emb": base64.b64encode(raw).decode("ascii")}


def test_D05_apoyos_repetidos_no_son_independientes(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    other = _unit([0, 1, 0, 0])
    # Origen: dos observaciones REPETIDAS (mismo embedding).
    # Destino: una compatible (v) y una contradictoria (other).
    d = tmp_path / "motor" / "identity_evidence"
    d.mkdir(parents=True)
    import json
    (d / "1.json").write_text(json.dumps({
        "schema": 1, "local_id": 1, "persons": {
            "S": [_emb_row(v, side=80.0), _emb_row(v, side=85.0)],
            "D": [_emb_row(v, side=80.0), _emb_row(other, side=80.0)],
        }}), encoding="utf-8")
    cn._EVIDENCE_CACHE.clear()
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        Config()) is False


# ===========================================================================
# D06 — vencimiento sin resultado terminal
# ===========================================================================

def test_D06_vencimiento_produce_resultado_terminal(tmp_path, monkeypatch):
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w = _real_worker(cfg, tmp_path)
    fake = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["now"])
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    assert "1:15:7" in w._hq_identity_pending
    fake["now"] = 1005.0
    # Vencimiento SIN trafico posterior (mantenimiento del ciclo).
    w._hq_prune_pending()
    assert "1:15:7" not in w._hq_identity_pending
    # Debe existir resolucion terminal verificable, no solo pop.
    assert int(w._hq_identity_terminal.get("expired", 0)) == 1
    # Cancelacion por flag OFF -> terminal "cancelled".
    fake["now"] = 1006.0
    w._hq_note_request("1:15:8", _obs([1, 0, 0, 0], side=20), "started")
    cfg.hq_identity_assist = False
    assert w._hq_birth_defer_active("1:15:8",
                                    _obs([1, 0, 0, 0], side=20)) is False
    assert int(w._hq_identity_terminal.get("cancelled", 0)) >= 1


# ===========================================================================
# D07 — correspondencia temporal y lectura de evidencia en ruta productiva
# ===========================================================================

def test_D07_temporal_desconocida_vs_incompatible_productivo(tmp_path):
    from motor.core.pipeline_contracts import FrameCandidate
    cfg = Config()
    cfg.hq_assist_max_age_s = 10.0
    w = _real_worker(cfg, tmp_path)
    cand_ok = FrameCandidate(
        candidate_id="hq-1", event_id="e1", local_id=1, camera_id="15",
        frame_idx=1, frame_ts=100.0, bucket_idx=0, quality=0.0,
        motion_ratio=0.0, priority=1)
    # Desconocida: sin timestamps en el contexto.
    st, _ = w._hq_temporal_state(cand_ok, {"event_id": "e1"})
    assert st == "unknown"
    # V4.6 F04/A05: un par aislado de timestamps NO es correspondencia
    # demostrable; se exige trazabilidad del fotograma original.
    st_pair, _ = w._hq_temporal_state(
        cand_ok, {"event_id": "e1", "ts": 100.0})
    assert st_pair == "unknown"
    # Demostrada: mismo instante + trazabilidad REAL del fotograma original.
    # V4.7 B02: exige fuente que recupere el fotograma y verifique huella.
    ctx_dem = {"event_id": "e1", "ts": 100.0, "frame_id": "f-1",
               "frame_bytes": 1234, "frame_sha256": "h-1",
               "frame_retrievable": True, "clock_domain": "captura"}
    st_self, _ = w._hq_temporal_state(cand_ok, ctx_dem)
    assert st_self == "unknown"  # auto-declaracion sin fuente real
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "h-1", "size": 1234, "ts": 100.0,
        "clock_domain": "captura"}
    st2, _ = w._hq_temporal_state(cand_ok, ctx_dem)
    assert st2 == "demonstrated"
    # Incompatible: desfase mayor que la tolerancia.
    st3, _ = w._hq_temporal_state(cand_ok, {"event_id": "e1", "ts": 500.0})
    assert st3 == "incompatible"


def test_D07_evidence_readback_verifica_final(tmp_path):
    from motor.core import evidence_readback as er
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    (ev_dir / "f1.jpg").write_bytes(b"\xff\xd8data\xff\xd9")
    sc = ev_dir / "f1.jpg.json"
    import json
    sc.write_text(json.dumps({"foto_id": "f1"}), encoding="utf-8")
    res = er.readback_evidence(str(tmp_path), 1, "15", "f1",
                               sidecar_path=str(sc))
    assert res["ok"] and res["sidecar_ok"]
    # contexto que usa el worker
    cfg = Config()
    w = _real_worker(cfg, tmp_path)
    w._verify_evidence_readback({"local_id": 1, "camera_id": "15",
                                 "_foto_id": "f1",
                                 "_sidecar_path": str(sc)})
    assert int(getattr(w, "evidence_readback_ok", 0)) == 1
    assert int(getattr(w, "evidence_readback_fail", 0)) == 0
    # Archivo ausente -> fallo de lectura honesto (no afirmar persistencia).
    w._verify_evidence_readback({"local_id": 1, "camera_id": "15",
                                 "_foto_id": "ausente"})
    assert int(getattr(w, "evidence_readback_fail", 0)) == 1


# ===========================================================================
# V45xx — matriz obligatoria (subconjunto ejecutado en este archivo)
# ===========================================================================

def test_V4501_registros_hq_simultaneos(tmp_path, monkeypatch):
    test_D01_registros_hq_independientes(tmp_path, monkeypatch)


def test_V4502_espera_expirada_sin_trafico(tmp_path, monkeypatch):
    test_D06_vencimiento_produce_resultado_terminal(tmp_path, monkeypatch)


def test_V4503_cancelacion_flag_off(tmp_path):
    cfg = Config(); cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w = _real_worker(cfg, tmp_path)
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    cfg.hq_identity_assist = False
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is False
    assert not w._hq_identity_pending


def test_V4506_duplicado_tras_aplicar():
    svc, s, v = _svc_session()
    o = _obs(v, side=120.0, sharp=300.0, key="hq1", event_id="e1",
             generation="g1")
    r1 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             idempotency_key="dup1")
    svc.release_hq_confirmation("dup1", applied=True)
    r2 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             idempotency_key="dup1")
    assert r1["status"] == "confirmed" and r2["status"] == "duplicate"


def test_V4511_geometria_desconocida_una_observacion(tmp_path):
    test_D04_geometria_desconocida_no_confirma(tmp_path)


def test_V4517_evidencia_repetida_fusion(tmp_path):
    test_D05_apoyos_repetidos_no_son_independientes(tmp_path)
