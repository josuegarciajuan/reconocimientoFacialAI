"""Equivalencia del precálculo de identidad fuera del lock (V4.3/T03.5).

Mismas entradas ⇒ mismas decisiones con y sin `prescore`; el precálculo se
reutiliza solo mientras la galería no cambia.
"""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService, Observation
from motor.core.store import FaceStore


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def _vec(seed: int, dim: int = 512):
    rng = np.random.default_rng(seed)
    return _unit(rng.normal(size=dim))


def _cfg():
    cfg = Config()
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    return cfg


def _obs(emb, ts, key="e:1:0", side=120.0):
    return Observation(embedding=emb, sharpness=60.0, det_score=0.9,
                       face_side=side, ts=ts, key=key, camera_id="22",
                       crop=b"jpg")


def _mk(tmp_path, name):
    store = FaceStore(str(tmp_path / f"{name}.pkl"))
    svc = AutonomousIdentityService(store, _cfg(), clock=lambda: 100.0)
    return store, svc


def _cod(p):
    if p is None or isinstance(p, str):
        return p
    return getattr(p, "cod", None)


def _feed(svc, obs_list, prescore):
    out = []
    for i, o in enumerate(obs_list):
        if prescore:
            svc.prescore(o, "22")
        d = svc.decide(o, local_id=1, camera_id="22",
                       session_key=f"1:22:{i % 3}")
        cod = _cod(d.person)
        if str(d.action) == "provisional":
            cod = "<provisional>"
        out.append((str(d.action), str(d.reason), round(float(d.score), 6),
                    cod, d.evidence_state))
    return out


def test_prescore_matches_plain_decisions(tmp_path):
    gal = [_vec(1), _vec(2)]
    observs = [
        _obs(_vec(1), 100.0, key="a"),   # match a persona existente
        _obs(_vec(2), 101.0, key="b"),   # match a otra
        _obs(_unit(_vec(1) + 0.05 * _vec(9)), 102.0, key="c"),
        _obs(_vec(3), 103.0, key="d"),   # desconocida
        _obs(_vec(4), 104.0, key="e"),   # desconocida
    ]
    store_a, svc_a = _mk(tmp_path, "a")
    store_b, svc_b = _mk(tmp_path, "b")
    for st in (store_a, store_b):
        st.add("P1", [gal[0]], [40.0], ["frontal"], sources=["enroll"])
        st.add("P2", [gal[1]], [40.0], ["frontal"], sources=["enroll"])
    v_a0 = store_a.version()
    v_b0 = store_b.version()
    dec_a = _feed(svc_a, [_obs(o.embedding, o.ts, o.key, o.face_side)
                          for o in observs], prescore=False)
    dec_b = _feed(svc_b, [_obs(o.embedding, o.ts, o.key, o.face_side)
                          for o in observs], prescore=True)
    assert dec_a == dec_b
    # El precálculo no altera la galería (misma versión antes y después).
    assert store_a.version() == v_a0
    assert store_b.version() == v_b0


def test_prescore_invalidates_when_gallery_changes(tmp_path):
    store, svc = _mk(tmp_path, "c")
    store.add("P1", [_vec(10)], [40.0], ["frontal"], sources=["enroll"])
    emb_new = _vec(11)
    o = _obs(emb_new, 100.0, key="x")
    svc.prescore(o, "22")
    # Cambia la galería entre el precálculo y la decisión: el resultado debe
    # recalcularse contra la versión nueva (no usar el cache obsoleto).
    store.add("P2", [emb_new], [40.0], ["frontal"], sources=["enroll"])
    d = svc.decide(o, local_id=1, camera_id="22", session_key="1:22:0")
    assert d.action == "match" and _cod(d.person) == "P2"
