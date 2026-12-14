"""Resolución tardía, memoria de cámara, salud de galerías y umbrales (2026-12-04).

Cubre la fase «no se pierde ninguna cara» y el antídoto contra galerías imán.
"""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.gallery_health import coherence, outliers, split_plan
from motor.core.identity_service import (
    DEFER,
    MATCH,
    PROVISIONAL,
    AutonomousIdentityService,
    Observation,
)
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

    def persons(self):
        return list(self._p)

    def person(self, cod):
        enc = self._p.get(cod)
        if enc is None:
            return None
        return {"encodings": enc, "poses": [None] * len(enc),
                "quality": [1.0] * len(enc), "added_at": [0.0] * len(enc),
                "sources": [None] * len(enc), "sil": [None] * len(enc),
                "appearance": {"desc": [], "ts": []}}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self._p.setdefault(cod, []).extend(
            [np.asarray(e, dtype=np.float32) for e in encodings])

    def add_appearance(self, cod, desc, ts=None, src=""):
        p = self.person(cod) or {}
        p.setdefault("appearance", {"desc": [], "ts": []})
        p["appearance"]["desc"].append(np.asarray(desc, dtype=np.float32))


class FakeSink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"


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
    cfg.identity_session_min_obs = 2
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.0
    cfg.identity_match_min_side = 40.0
    cfg.identity_excellent_sharpness = 1e9
    cfg.identity_pose_aware = False
    cfg.identity_cam_memory_cos = 0.58
    cfg.identity_cam_memory_ttl_s = 90.0
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, *, side=120.0, ts=1000.0, key="k", crop=None, yaw=0.0,
         sharpness=200.0):
    return Observation(embedding=emb, sharpness=sharpness, det_score=0.95,
                       face_side=side, ts=ts, key=key, camera_id="16",
                       crop=crop, yaw=yaw)


# --------------------------------------------------------------------------
# Resolución tardía
# --------------------------------------------------------------------------

def test_sesion_caducada_se_resuelve_y_se_publica():
    """Una pista que caduca sin confirmar NO se tira: queda en `pending` y el
    worker la publica con su mejor recorte y el frame completo."""
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=1.0, identity_session_min_obs=2,
               identity_late_birth_policy="always")
    store = FakeStore({})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "LATE1")
    svc.decide(_obs(_e(3), ts=clock.t, key="evt:1:0"), local_id=1,
               camera_id="16", session_key="1:16:1")
    svc.attach_media("1:16:1", "evt:1:0", b"jpeg", b"frame-completo")
    clock.advance(10)
    svc.decide(_obs(_e(5), ts=clock.t, key="evt:2:0"), local_id=1,
               camera_id="17", session_key="1:17:1")
    pend = svc.take_pending()
    assert len(pend) == 1
    assert pend[0].action == PROVISIONAL and pend[0].reason == "late_new"
    assert pend[0].representative.crop == b"jpeg"
    assert pend[0].representative.frame == b"frame-completo"

    sink = FakeSink()
    w = InferenceWorker.__new__(InferenceWorker)
    w.store, w.cfg, w.sink = store, cfg, sink
    w.generation, w.local_id = "g", 1
    w.admission_reasons = {}
    w.admission_skipped = w.admitted = w.torso_admitted = 0
    w._pose_cache, w._sil_cache = {}, {}
    w.matches = w.provisional = w.reinforced = w.late_published = 0
    w.identity = svc
    w._enqueue_consolidation = lambda p: None
    d = pend[0]
    w._apply_decision(d, {
        "crop": d.representative.crop, "event_id": "evt", "camera_id": "16",
        "local_id": 1, "ts": d.representative.ts, "bbox": [], "frame_idx": 1,
        "side": d.representative.face_side, "pose": d.representative.pose,
        "yaw": 0.0, "pitch": 0.0, "profile_only": False,
        "session_key": d.session_key, "embedding": None,
        "sharpness": d.representative.sharpness,
        "rep_key": d.representative.key,
    })
    assert sink.calls and sink.calls[0]["person"] == "LATE1"
    assert sink.calls[0]["verdict"] == "provisional"
    # la admisión de alta usa los mejores embeddings de la sesión
    assert "LATE1" in store.persons()


def test_sesion_conserva_un_solo_frame_en_la_mejor_observacion():
    """Un frame pesado por sesión: el mejor según `quality_rank` manda."""
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=100.0, identity_session_min_obs=10,
               identity_pose_gate=False, identity_late_birth_policy="always")
    svc = AutonomousIdentityService(FakeStore({}), cfg, clock=clock,
                                    code_factory=lambda: "X")
    base = _e(3)
    svc.decide(_obs(base, key="k1", ts=clock.t, sharpness=100.0),
               local_id=1, camera_id="16", session_key="1:16:1")
    svc.attach_media("1:16:1", "k1", b"c1", b"f1")
    clock.advance(1)
    svc.decide(_obs(base, key="k2", ts=clock.t, sharpness=300.0),
               local_id=1, camera_id="16", session_key="1:16:1")
    svc.attach_media("1:16:1", "k2", b"c2", b"f2")
    clock.advance(1)
    svc.decide(_obs(base, key="k3", ts=clock.t, sharpness=50.0),
               local_id=1, camera_id="16", session_key="1:16:1")
    svc.attach_media("1:16:1", "k3", b"c3", b"f3")

    session = svc._sessions["1:16:1"][0]
    by_key = {o.key: o for o in session.observations}
    assert [o.key for o in session.observations if o.frame] == ["k2"]
    assert by_key["k2"].frame == b"f2"
    assert by_key["k1"].crop == b"c1" and by_key["k3"].crop == b"c3"
    assert session.best_frame() == b"f2"

    # Al caducar, la decisión tardía transporta el frame de la mejor.
    clock.advance(200)
    svc.tick()
    pend = svc.take_pending()
    assert pend and pend[0].representative.frame == b"f2"
    assert pend[0].representative.crop == b"c2"


def test_stash_media_con_save_original_frame_false_no_guarda_frame():
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=100.0, identity_session_min_obs=10,
               save_original_frame=False, busto_enabled=False)
    svc = AutonomousIdentityService(FakeStore({}), cfg, clock=clock,
                                    code_factory=lambda: "X")
    svc.decide(_obs(_e(3), key="evt:1:0"), local_id=1, camera_id="16",
               session_key="1:16:1")
    w = InferenceWorker.__new__(InferenceWorker)
    w.cfg = cfg
    w.identity = svc
    w.encode = lambda _img: b"crop-bytes"
    w.crop = lambda img, _face: img
    img = np.zeros((20, 20, 3), dtype=np.uint8)
    w._stash_media("1:16:1", "evt:1:0", img, None, [0, 0, 10, 10])
    obs = svc._sessions["1:16:1"][0].observations[0]
    assert obs.crop == b"crop-bytes"
    assert not obs.frame


def test_sesion_tardia_con_match_publica_match_no_persona_nueva():
    clock = Clock()
    cfg = _cfg(identity_session_ttl_s=1.0, identity_session_min_obs=2)
    base = _e(0)
    store = FakeStore({"P1": [base]})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "NOPE")
    # Perfil: la cara no decide sola y la sesión espera; al caducar se resuelve
    # por el centroide de la sesión contra la galería.
    svc.decide(_obs(_mix(base, _e(1), 0.99), ts=clock.t, key="evt:1:0",
                    yaw=85.0),
               local_id=1, camera_id="21", session_key="1:21:1")
    clock.advance(10)
    svc.decide(_obs(_e(4), ts=clock.t, key="evt:2:0"), local_id=1,
               camera_id="17", session_key="1:17:1")
    pend = svc.take_pending()
    assert len(pend) == 1 and pend[0].action == MATCH
    assert pend[0].person == "P1" and pend[0].reason == "late_match"


# --------------------------------------------------------------------------
# Memoria de cámara
# --------------------------------------------------------------------------

def test_memoria_de_camara_hereda_la_persona():
    clock = Clock()
    cfg = _cfg(centroid_match_threshold=0.85, centroid_secure_threshold=0.90)
    base = _e(0)
    store = FakeStore({"P1": [base]})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "X")
    # 1) match seguro (memoria aprendida)
    d1 = svc.decide(_obs(_mix(base, _e(1), 0.99), ts=clock.t), local_id=1,
                    camera_id="16")
    assert d1.action == MATCH
    # 2) cara a 0.60 (no llega al umbral de match) pero coherente con la
    #    memoria reciente de la MISMA cámara -> se hereda la persona.
    clock.advance(30)
    d2 = svc.decide(_obs(_mix(base, _e(2), 0.60), ts=clock.t), local_id=1,
                    camera_id="16")
    assert d2.action == MATCH and d2.reason == "camera_memory"


def test_memoria_de_camara_caduca():
    clock = Clock()
    cfg = _cfg(centroid_match_threshold=0.85, centroid_secure_threshold=0.90,
               identity_cam_memory_ttl_s=10.0)
    base = _e(0)
    store = FakeStore({"P1": [base]})
    svc = AutonomousIdentityService(store, cfg, clock=clock,
                                    code_factory=lambda: "X")
    svc.decide(_obs(_mix(base, _e(1), 0.99), ts=clock.t), local_id=1, camera_id="16")
    clock.advance(120)
    d = svc.decide(_obs(_mix(base, _e(2), 0.60), ts=clock.t), local_id=1,
                   camera_id="16")
    assert d.reason != "camera_memory"


# --------------------------------------------------------------------------
# Salud de galerías
# --------------------------------------------------------------------------

def test_coherencia_detecta_galeria_iman():
    limpia = [_e(0), _e(0, noise=0.05, seed=1), _e(0, noise=0.05, seed=2)]
    iman = [_e(0), _e(1), _e(2), _e(3)]
    assert coherence(FakeStore({"A": limpia}), "A") > 0.8
    assert coherence(FakeStore({"B": iman}), "B") < 0.2


def test_outliers_y_split():
    importa = _e(0)
    store = FakeStore({"B": [importa, _e(0, noise=0.02, seed=1),
                             _e(0, noise=0.02, seed=2), _e(0, noise=0.02, seed=3),
                             _e(7)]})
    out = outliers(store, "B")
    assert out == [4]
    grupos = split_plan(FakeStore({"C": [_e(0), _e(0, noise=0.02, seed=1),
                                         _e(0, noise=0.02, seed=2),
                                         _e(5), _e(5, noise=0.02, seed=3),
                                         _e(5, noise=0.02, seed=4)]}), "C")
    assert grupos is not None and sorted(len(g) for g in grupos) == [3, 3]


# --------------------------------------------------------------------------
# Umbral propio para caras pequeñas
# --------------------------------------------------------------------------

def test_cara_pequena_usa_su_propio_umbral_y_margen():
    base = _e(0)
    store = FakeStore({"P1": [base]})
    cfg = _cfg(identity_small_face_secure=0.65, identity_small_face_margin=0.10)
    svc = AutonomousIdentityService(store, cfg, clock=Clock(),
                                    code_factory=lambda: "X")
    # 0.60: por encima del secure general (0.52) pero por debajo del de caras
    # pequeñas (0.65) -> NO se publica como match contundente.
    d = svc.decide(_obs(_mix(base, _e(1), 0.60), side=33.0), local_id=1,
                   camera_id="16")
    assert not (d.action == MATCH and d.reason == "match_small_secure")
    # 0.70 con margen: sí.
    d2 = svc.decide(_obs(_mix(base, _e(1), 0.70), side=33.0, ts=1001.0,
                         key="k2"), local_id=1, camera_id="16")
    assert d2.action == MATCH and d2.reason == "match_small_secure"
