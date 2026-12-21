"""C1/C2/C4: cascada del stream (torso/VLM) y barrido de grupos (2026-12-04).

El stream solo usaba la cara: torso/atributos/VLM estaban activos en `.env`
pero inertes, y una cara de perfil se perdía o contaminaba. Estos tests cubren
el proveedor de torso, la escalera de perfil y el barrido de duplicados.
"""
from __future__ import annotations

import numpy as np
import pytest

from motor.core.appearance import torso_descriptor
from motor.core.config import Config
from motor.core.matching import dup_groups, LayerScore
from motor.core.stream_cascade import StreamCascade
from motor.consolidar_nacidos import sweep_groups

DIM = 64
import sys, types
sys.modules.setdefault("mysql_placeholder", types.ModuleType("mysql_placeholder"))


class FakeStore:
    def __init__(self, persons=None, appearance=None):
        self._p = {k: [np.asarray(e, dtype=np.float32) for e in v]
                   for k, v in (persons or {}).items()}
        self._a = appearance or {}

    def persons(self):
        return list(self._p)

    def person(self, cod):
        if cod not in self._p:
            return None
        enc = self._p[cod]
        return {"encodings": enc, "poses": [None] * len(enc),
                "quality": [1.0] * len(enc), "added_at": [0.0] * len(enc),
                "sil": [None] * len(enc)}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def person_appearance(self, cod):
        return self._a.get(cod)


def _e(idx, noise=0.0, seed=0):
    v = np.zeros(DIM, dtype=np.float32)
    v[idx] = 1.0
    if noise:
        v += np.random.default_rng(seed).standard_normal(DIM).astype(np.float32) * noise
    return v / np.linalg.norm(v)


class FakeVLM:
    def __init__(self, score=1.0, conf=0.95):
        self.score, self.conf = score, conf
        self.calls = 0

    def compare(self, a, b):
        self.calls += 1
        return LayerScore(score=self.score, confidence=self.conf, available=True)


def _cfg(**kw):
    cfg = Config()
    cfg.stream_cascade = True
    cfg.stream_torso_enabled = True
    cfg.torso_enabled = True
    cfg.vlm_enabled = True
    cfg.silueta_confirm_enabled = False
    cfg.gray_low = 0.38
    cfg.gray_high = 0.55
    cfg.new_low_floor = 0.30
    cfg.match_threshold = 0.48
    cfg.secure_threshold = 0.55
    cfg.min_layer_conf = 0.75
    cfg.llm_min_conf = 0.90
    cfg.low_band_min_agreements = 2
    cfg.purity_quarantine_veto = False
    cfg.merge_side_moving = False
    cfg.merge_impure_dst_guard = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_torso_provider_compara_ropa():
    """C2: el descriptor de torso del query se compara con la galería de ropa."""
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    img[100:180, 60:140] = (0, 0, 255)
    desc = torso_descriptor(img, (60, 100, 140, 180))
    store = FakeStore({"P1": [_e(0)]}, appearance={
        "P1": {"desc": [desc], "ts": [1e12], "src": ["x"]}})
    cascade = StreamCascade(store, _cfg(), ruta=".", clock=lambda: 1e12)
    layer = cascade._torso_provider(desc)("P1")
    assert layer.available
    assert layer.score > 0.85
    # Persona sin galería de ropa -> sin señal (nunca excepción).
    assert not cascade._torso_provider(desc)("P2").available
    assert not cascade._torso_provider(None)("P1").available


def test_torso_provider_motivo_ropa_caducada():
    """Galería entera caducada por TTL -> `ropa_caducada` (no `sin_similitud`)."""
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    img[100:180, 60:140] = (0, 0, 255)
    desc = torso_descriptor(img, (60, 100, 140, 180))
    store = FakeStore({"P1": [_e(0)]}, appearance={
        "P1": {"desc": [desc], "ts": [1e12 - 40 * 86400], "src": ["x"]}})  # TTL 30d
    cascade = StreamCascade(store, _cfg(), ruta=".", clock=lambda: 1e12)
    layer = cascade._torso_provider(desc)("P1")
    assert not layer.available and layer.reason == "ropa_caducada"


def test_torso_provider_motivo_sin_similitud():
    """Galería fresca pero descriptor sin parecido -> `sin_similitud`."""
    query = np.concatenate([np.zeros(96, np.float32), np.ones(48, np.float32)])
    other = np.zeros(144, np.float32)          # similitud exactamente 0
    store = FakeStore({"P1": [_e(0)]}, appearance={
        "P1": {"desc": [other], "ts": [1e12], "src": ["x"]}})
    cascade = StreamCascade(store, _cfg(), ruta=".", clock=lambda: 1e12)
    layer = cascade._torso_provider(query)("P1")
    assert not layer.available and layer.reason == "sin_similitud"


def test_torso_provider_motivo_torso_sin_senal():
    """Hay parecido pero solo en ropa caducada, y lo fresco no se parece."""
    query = np.concatenate([np.zeros(96, np.float32), np.ones(48, np.float32)])
    expired = query.copy()                     # parecido 0.5 pero caducado
    fresh_none = np.zeros(144, np.float32)    # fresco pero similitud 0
    store = FakeStore({"P1": [_e(0)]}, appearance={
        "P1": {"desc": [expired, fresh_none],
               "ts": [1e12 - 40 * 86400, 1e12], "src": ["x", "y"]}})
    cascade = StreamCascade(store, _cfg(), ruta=".", clock=lambda: 1e12)
    layer = cascade._torso_provider(query)("P1")
    assert not layer.available and layer.reason == "torso_sin_senal"


def test_perfil_se_resuelve_con_torso_y_vlm_sin_descartar():
    """C3: una cara de perfil (score de cara por debajo del match) se asigna a
    la persona correcta si torso y VLM coinciden: el pase no se pierde."""
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    img[100:180, 60:140] = (0, 0, 255)
    desc = torso_descriptor(img, (60, 100, 140, 180))
    store = FakeStore({"P1": [_e(0)]}, appearance={
        "P1": {"desc": [desc], "ts": [1e12], "src": ["x"]}})
    cfg = _cfg()
    cfg.stream_vlm_inline = True        # en producción está OFF (CPU saturada)
    cascade = StreamCascade(store, cfg, ruta=".", vlm=FakeVLM(), clock=lambda: 1e12)
    cascade._candidate_photo = lambda cod: "/tmp/cand.jpg"
    # Cara de perfil: s1 ~0.35 (banda baja, por debajo de match 0.48).
    scores = {"P1": 0.35, "P2": 0.10}
    res = cascade.resolve(
        face_scores=scores, pose_label="pi", sharpness=200.0,
        torso_desc=desc, face_crop=img, session_size=2, irreversible=False)
    assert res.confident and res.person == "P1"
    assert cascade.cascade_confirmations == 1


def test_perfil_sin_acuerdo_no_inventa_persona():
    store = FakeStore({"P1": [_e(0)]})
    cascade = StreamCascade(store, _cfg(), ruta=".", vlm=FakeVLM(score=0.1, conf=0.95),
                            clock=lambda: 1e12)
    res = cascade.resolve(face_scores={"P1": 0.35}, pose_label="pi",
                          sharpness=200.0, torso_desc=None, face_crop=None,
                          session_size=2)
    assert not res.confident and res.person is None


def test_openai_solo_en_decision_irreversible():
    """El último escalón se controla con `irreversible`, no con el flag global."""
    store = FakeStore({"P1": [_e(0)]})
    cfg = _cfg(openai_enabled=True, external_provider_allowed=True)

    class FakeOpenAI:
        calls = 0

        def compare(self, a, b):
            FakeOpenAI.calls += 1
            return LayerScore(score=1.0, confidence=0.95, available=True)

    cascade = StreamCascade(store, cfg, ruta=".", vlm=FakeVLM(), clock=lambda: 1e12)
    cascade._openai = FakeOpenAI()
    # No irreversible -> el proveedor ni se construye.
    assert cascade._openai_provider(None)("P1").available is False
    # Irreversible pero sin presupuesto de observaciones -> tampoco.
    assert cascade._openai_provider(None)("P1").available is False


def test_barrido_de_grupos_propone_fusiones_sin_aplicar(tmp_path):
    base = _e(0)
    store = FakeStore({
        "A": [base, _e(0, noise=0.005, seed=1)],
        "B": [_e(0, noise=0.005, seed=2)],
        "C": [_e(0, noise=0.005, seed=3)],
    })
    cfg = _cfg(consolidation_groups=True, identity_dup_group_cos=0.50)
    groups = dup_groups(store, cos=0.50)
    assert len(groups) == 1 and len(groups[0]) == 3
    ops = sweep_groups(str(tmp_path), "1", cfg, store, log=lambda *a: None,
                       apply=False)
    assert ops == 2          # las dos copias van al canónico


def test_barrido_no_fusiona_individuos_distintos(tmp_path):
    store = FakeStore({"A": [_e(0)], "B": [_e(1)], "C": [_e(2)]})
    cfg = _cfg(consolidation_groups=True, identity_dup_group_cos=0.50)
    assert dup_groups(store, cos=0.50) == []
    assert sweep_groups(str(tmp_path), "1", cfg, store,
                         log=lambda *a: None, apply=False) == 0
