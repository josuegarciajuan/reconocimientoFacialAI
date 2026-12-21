"""Agrupación de identidad: admisión verificada, nacimiento con evidencia,
consolidación entre pendientes y cuarentena de galerías (2026-12-07).

Estas pruebas reproducen los defectos medidos en producción:
- los matches por memoria de cámara y los refuerzos NO enriquecían la galería
  (llegaban con score=0 y se rechazaban por `gray_score`);
- una observación aislada caducada se convertía en persona (`late_new`);
- la consolidación excluía a los pendientes entre sí y los confirmaba como
  nuevas sin haberlos comparado;
- `_drop_magnet` lanzaba una excepción silenciosa con arrays NumPy.
"""
from __future__ import annotations

from types import SimpleNamespace
import time

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import (
    DEFER,
    MATCH,
    PROVISIONAL,
    REINFORCE,
    AutonomousIdentityService,
    Observation,
)
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker

DIM = 64


def _e(i, noise=0.0, seed=0):
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    if noise:
        v += np.random.default_rng(seed).standard_normal(DIM).astype(np.float32) * noise
    return v / np.linalg.norm(v)


def _mix(a, b, cos):
    v = cos * a + float(np.sqrt(max(0.0, 1 - cos * cos))) * b
    return v / np.linalg.norm(v)


class FakeStore:
    def __init__(self, persons=None):
        self._p = {k: [np.asarray(e, dtype=np.float32) for e in v]
                   for k, v in (persons or {}).items()}
        self.added = []

    def persons(self):
        return list(self._p)

    def person(self, cod):
        enc = self._p.get(cod)
        if enc is None:
            return None
        return {"encodings": enc, "poses": ["f"] * len(enc),
                "quality": [1.0] * len(enc), "added_at": [0.0] * len(enc),
                "sources": [None] * len(enc), "sil": [None] * len(enc),
                "appearance": {"desc": [], "ts": [], "src": []}}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        # ndarray REAL: el bug de `_drop_magnet` era el `or []` sobre esto.
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self.added.append((cod, len(encodings)))
        self._p.setdefault(cod, []).extend(
            [np.asarray(e, dtype=np.float32) for e in encodings])

    # API que usa la consolidación (snapshot/journal) en el store real.
    def save_snapshot_bytes(self, out_path):
        return None

    def merge_undoable(self, dst, src):
        moved = len(self._p.get(src) or [])
        self._p.setdefault(dst, [])
        self._p[dst].extend(self._p.pop(src, []))
        return {"encodings_moved": moved}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += d


def _cfg(**kw):
    cfg = Config()
    cfg.identity_score_mode = "centroid"
    cfg.centroid_match_threshold = 0.40
    cfg.centroid_secure_threshold = 0.52
    cfg.centroid_margin = 0.05
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.0
    cfg.identity_match_min_side = 10.0
    cfg.identity_session_min_obs = 2
    cfg.identity_excellent_sharpness = 1e9
    cfg.identity_pose_aware = False
    # V4.5: estas pruebas fijan el camino base (sin las guardas de integridad
    # activadas globalmente por defecto); las guardas se prueban en U04/V45.
    cfg.purity_quarantine_veto = False
    cfg.merge_side_moving = False
    cfg.merge_impure_dst_guard = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, *, side=120.0, ts=1000.0, key="k", sharp=200.0, yaw=0.0):
    return Observation(embedding=emb, sharpness=sharp, det_score=0.95,
                       face_side=side, ts=ts, key=key, camera_id="17",
                       yaw=yaw)


# ---------------------------------------------------------------------------
# 1) Admisión de memoria de cámara y refuerzos
# ---------------------------------------------------------------------------

def _worker(tmp_path, store, cfg, face_emb, sink):
    class _Face:
        embedding = face_emb
        bbox = (0, 0, 400, 400)
        det_score = 0.95

    cand = FrameCandidate(candidate_id="evt:c0", event_id="evt", local_id=1,
                          camera_id="17", frame_idx=0, frame_ts=time.time(),
                          bucket_idx=0)

    class _Broker:
        def __init__(self):
            self.items = [cand]

        def pop(self):
            return self.items.pop(0) if self.items else None

        def complete(self, c):
            pass

        def pending(self):
            return len(self.items)

    identity = AutonomousIdentityService(store, cfg, code_factory=lambda: "NUEVA1")
    w = InferenceWorker(
        broker=_Broker(), supervisor=SimpleNamespace(
            complete_with=lambda release, c: release(c)),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=cfg, sink=sink,
        identity=identity, generation="g", local_id=1,
        review_root=str(tmp_path),
        analyze_fn=lambda img: [_Face()],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c")
    return w, identity


def test_match_por_memoria_de_camara_enriquece_la_galeria(tmp_path):
    """Un `camera_memory` válido debe añadir su embedding (antes score=0 lo
    rechazaba como `gray_score` y la galería quedaba congelada)."""
    emb = _e(0)
    store = FakeStore({"P1": [_e(5)]})
    cfg = _cfg(identity_admit_min_side=0.0, identity_cam_memory_cos=0.50,
               identity_gallery_min_side=0.0)
    calls = []

    class _Sink:
        def apply(self, d):
            calls.append(d)
            return "applied"

    w, identity = _worker(tmp_path, store, cfg, emb.tolist(), _Sink())
    from motor.core.identity_service import Observation
    import time as _time

    identity._remember_cam(1, "17",
                           Observation(embedding=emb, face_side=400.0,
                                       ts=_time.time()), "P1", 0.9)
    w.process_once()

    assert calls and calls[0]["reason"] == "camera_memory"
    assert any(cod == "P1" for cod, _ in store.added), store.added


def test_refuerzo_expone_su_evidencia_de_sesion():
    """`REINFORCE` debe transportar la coherencia con la sesión, no 0."""
    clock = Clock()
    store = FakeStore({})
    svc = AutonomousIdentityService(store, _cfg(), clock=clock,
                                    code_factory=lambda: "N1")
    svc.decide(_obs(_e(0), ts=clock.t, sharp=30.0), local_id=1, camera_id="17",
               session_key="1:17:1")
    d2 = svc.decide(_obs(_e(0), ts=clock.t, sharp=40.0), local_id=1,
                    camera_id="17", session_key="1:17:1")
    assert d2.action == PROVISIONAL
    d3 = svc.decide(_obs(_e(0), ts=clock.t + 1, sharp=90.0), local_id=1,
                    camera_id="17", session_key="1:17:1")
    assert d3.action == REINFORCE
    assert d3.admission_verified is True
    assert d3.admission_score > 0.9


def test_observacion_suelta_caducada_no_crea_persona():
    """Una sola observación no reconocida NO se convierte en persona."""
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=1.0)
    store = FakeStore({})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "NO")
    svc.decide(_obs(_e(0), ts=clock.t), local_id=1, camera_id="17",
               session_key="1:17:1")
    clock.advance(10)
    svc.decide(_obs(_e(1), ts=clock.t), local_id=1, camera_id="17",
               session_key="1:17:2")
    assert svc.take_pending() == []
    assert svc.stats()["late_birth_suppressed"] == 1
    assert store.persons() == []


def test_observacion_recurrente_confirma_un_unico_nacimiento():
    """La misma persona vista dos veces (pistas distintas) nace UNA vez."""
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=1.0, identity_candidate_min_span_s=0.0)
    store = FakeStore({})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "C1")
    svc.decide(_obs(_e(0), ts=clock.t), local_id=1, camera_id="17",
               session_key="1:17:1")
    clock.advance(10)
    svc.decide(_obs(_e(1), ts=clock.t), local_id=1, camera_id="17",
               session_key="1:17:2")  # caduca la 1ª -> candidato
    clock.advance(1)
    d = svc.decide(_obs(_e(0), ts=clock.t), local_id=1, camera_id="17",
                   session_key="1:17:3")
    assert d.action == PROVISIONAL and d.reason == "candidate_confirmed"
    assert d.person == "C1"
    clock.advance(10)
    svc.decide(_obs(_e(3), ts=clock.t), local_id=1, camera_id="17",
               session_key="1:17:4")
    assert svc.stats()["provisional_created"] == 1


# ---------------------------------------------------------------------------
# 2) Cuarentena de galerías imán con arrays NumPy
# ---------------------------------------------------------------------------

def test_drop_magnet_excluye_galeria_incoherente():
    store = FakeStore({"IMAN": [_e(0), _e(1), _e(2), _e(3)],
                       "LIMPIA": [_e(0), _e(0, 0.01, 1), _e(0, 0.01, 2)]})
    cfg = _cfg(identity_gallery_min_coherence=0.30)
    svc = AutonomousIdentityService(store, cfg, code_factory=lambda: "X")
    scores = {"IMAN": 0.60, "LIMPIA": 0.58}
    out = svc._drop_magnet(scores)
    assert "IMAN" not in out and "LIMPIA" in out


# ---------------------------------------------------------------------------
# 3) Consolidación: pendientes entre sí
# ---------------------------------------------------------------------------

def _queue(tmp_path, cods, age_s=10_000.0):
    import json
    import os
    import time

    p = os.path.join(str(tmp_path), "motor", "pending", "1", "pending.jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    now = time.time()
    with open(p, "w", encoding="utf-8") as fh:
        for c in cods:
            fh.write(json.dumps({"cod": c, "ts": now - age_s, "attempts": 0,
                                 "pose": None, "created": now - age_s}) + "\n")
    return p


def test_consolidacion_compara_pendientes_entre_si(tmp_path, monkeypatch):
    from motor import consolidar_nacidos as cn

    monkeypatch.setattr(cn, "_merge_bd", lambda *a, **k: None)
    monkeypatch.setattr(cn, "_merge_folders", lambda *a, **k: None)
    store = FakeStore({"A": [_e(0)], "B": [_mix(_e(0), _e(4), 0.90)]})
    cfg = _cfg()
    _queue(tmp_path, ["A", "B"])
    cn.run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None)
    assert store.persons() == ["A"] or len(store.persons()) == 1


def test_consolidacion_no_confirma_sin_comparar(tmp_path, monkeypatch):
    from motor import consolidar_nacidos as cn

    monkeypatch.setattr(cn, "_merge_bd", lambda *a, **k: None)
    monkeypatch.setattr(cn, "_merge_folders", lambda *a, **k: None)
    store = FakeStore({"A": [_e(0)]})
    cfg = _cfg()
    p = _queue(tmp_path, ["A"])
    for _ in range(10):
        cn.run_once(str(tmp_path), "1", cfg, store, log=lambda *a: None,
                    confirm_after_s=0.0)
    assert cn.pending_count(str(tmp_path), "1") == 1
    assert store.persons() == ["A"]
