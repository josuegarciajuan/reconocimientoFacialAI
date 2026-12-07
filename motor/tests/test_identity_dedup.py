"""Tests de deduplicación/admisión a galería y foto de busto del stream.

Cubre las guardas que evitan que el worker reinyecte el MISMO embedding en cada
decisión (duplicados) y que la galería crezca sin límite, además del recorte de
busto nativo que sustituye al crop tight de display.
"""
from __future__ import annotations

from types import SimpleNamespace
import time

import numpy as np

from motor.core.config import Config
from motor.core.store import FaceStore
from motor.core.superres import busto_frame
from motor.stream_inference_worker import (
    InferenceWorker,
    should_admit,
)


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


class MiniStore:
    """Galería mínima en memoria (solo lectura) para probar should_admit."""

    def __init__(self, persons=None):
        self._p = {k: [_unit(e) for e in v] for k, v in (persons or {}).items()}

    def persons(self):
        return list(self._p.keys())

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None


def _cfg(**kw):
    cfg = Config()
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# -- should_admit -----------------------------------------------------------

def test_should_admit_rejects_near_duplicate():
    emb = _unit([1, 0, 0, 0])
    store = MiniStore({"P1": [emb]})
    ok, reason = should_admit(store, "P1", emb, sharpness=40.0,
                              face_side=100.0, cfg=_cfg())
    assert ok is False and reason == "dup"


def test_should_admit_rejects_without_margin():
    e0 = _unit([1, 0, 0, 0])
    e1 = _unit([0, 1, 0, 0])
    store = MiniStore({"P1": [e0], "P2": [e1]})
    ambiguous = _unit(e0 + e1)          # 0.707 contra P1 y contra P2
    ok, reason = should_admit(store, "P1", ambiguous, sharpness=40.0,
                              face_side=100.0, cfg=_cfg())
    assert ok is False and reason == "no_margin"


def test_should_admit_rejects_small_and_blur():
    emb = _unit([1, 0, 0, 0])
    store = MiniStore()
    assert should_admit(store, "N", emb, 40.0, 20.0, _cfg())[1] == "small"
    assert should_admit(store, "N", emb, 1.0, 100.0,
                        _cfg(identity_min_sharpness=25.0))[1] == "blur"


def test_bootstrap_admits_small_face_to_avoid_orphan_identity():
    """El alta usa el suelo de EXISTENCIA, no el de galería.

    Una cara de 45 px (entre identity_min_face_side=30 y
    identity_gallery_min_side=56) debe poder registrar su encoding en el alta:
    si la identidad provisional quedara sin encodings, la siguiente observación
    no la vería en la galería y crearía otra (duplicado).
    """
    emb = _unit([1, 0, 0, 0])
    store = MiniStore()
    assert should_admit(store, "NEW", emb, 40.0, 45.0, _cfg())[1] == "small"
    ok, reason = should_admit(store, "NEW", emb, 40.0, 45.0, _cfg(),
                              bootstrap=True)
    assert ok is True and reason == "ok"


def test_should_admit_caps_instead_of_growing():
    e0 = _unit([1, 0, 0, 0])
    store = MiniStore({"P1": [e0, _unit([0.3, 1, 0, 0])]})
    cfg = _cfg(identity_max_encodings=2)
    # cos ~0.89 contra e0: por encima de admission_cosine pero por debajo de dup.
    ok, reason = should_admit(store, "P1", _unit([1, 0.5, 0, 0]),
                              sharpness=40.0, face_side=100.0, cfg=cfg)
    assert ok is True and reason == "capped"


# -- tope real en el worker -------------------------------------------------

class _Face:
    def __init__(self, embedding, bbox=(0, 0, 100, 100), det_score=0.9):
        self.embedding = embedding
        self.bbox = bbox
        self.det_score = det_score


class _Broker:
    def __init__(self, items):
        self.items = list(items)

    def pop(self):
        return self.items.pop(0) if self.items else None

    def pending(self):
        return len(self.items)


class _Supervisor:
    def complete_with(self, release, candidate):
        release(candidate)


class _Sink:
    def apply(self, d):
        return "applied"


def _cand():
    from motor.core.pipeline_contracts import FrameCandidate

    return FrameCandidate(candidate_id="evt:c0", event_id="evt", local_id=1,
                          camera_id="17", frame_idx=0, frame_ts=time.time(),
                          bucket_idx=0)


def test_max_encodings_cap_keeps_gallery_size(tmp_path):
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    e0 = _unit([1, 0, 0, 0])
    e1 = _unit([0, 1, 0, 0])
    store.add("P1", [e0, e1], [30.0, 40.0], [None, None])
    assert store.count("P1") == 2

    cfg = _cfg(identity_max_encodings=2, identity_gallery_min_side=56.0,
               identity_match_min_side=0.0)
    query = _unit(e0 + e1)             # centroide de P1 -> match
    face = _Face(query.tolist(), bbox=(0, 0, 100, 100))

    w = InferenceWorker(
        broker=_Broker([_cand()]), supervisor=_Supervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=cfg, sink=_Sink(),
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
    )
    w.process_once()

    assert store.count("P1") == 2
    assert w.admission_reasons.get("capped") == 1
    assert w.admitted == 1


# -- foto de display --------------------------------------------------------

def test_busto_frame_is_larger_than_tight_crop():
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    bbox = (80, 80, 120, 120)
    tight = img[80:120, 80:120]
    busto = busto_frame(img, bbox, Config())
    assert busto.size > tight.size
    assert busto.shape[0] > tight.shape[0] and busto.shape[1] > tight.shape[1]


# -- admisión de caras 40-55 px con match seguro (2026-12-03) ---------------

def test_secure_match_admits_medium_face_to_gallery():
    """Una cara de 45 px bien identificada debe poder entrenar la galería.

    Sin esto las personas se quedan con un único encoding (149 de 162 en
    producción) y el centroide no aprende poses nuevas.
    """
    e0 = _unit([1, 0, 0, 0])
    store = MiniStore({"P1": [e0]})
    cfg = _cfg(identity_gallery_min_side=56.0, identity_match_min_side=40.0)
    q = _unit([1, 0.4, 0, 0])
    # Sin `secure` la guarda de galería la rechaza.
    assert should_admit(store, "P1", q, 40.0, 45.0, cfg)[1] == "small"
    ok, reason = should_admit(store, "P1", q, 40.0, 45.0, cfg, secure=True)
    assert ok is True and reason == "ok"
    # Reversible: con la bandera apagada vuelve a rechazarse.
    cfg.identity_secure_admission = False
    assert should_admit(store, "P1", q, 40.0, 45.0, cfg, secure=True)[1] == "small"


# -- pistas: asociación por centro y caducidad por tiempo -------------------

def _worker(tmp_path, cfg=None):
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    return InferenceWorker(
        broker=_Broker([]), supervisor=_Supervisor(),
        buffer_for=lambda c: None, release=lambda c: None,
        store=store, cfg=cfg or _cfg(), generation="g", local_id=1,
        review_root=str(tmp_path),
    )


def test_track_follows_center_shift_beyond_iou(tmp_path):
    w = _worker(tmp_path)
    tid1 = w._track_for("21", (100, 100, 160, 160), 10, ts=1000.0)
    # La caja se mueve (IoU bajo) pero el centro sigue cerca: misma pista.
    tid2 = w._track_for("21", (130, 105, 195, 170), 20, ts=1000.5)
    assert tid2 == tid1


def test_track_expires_by_real_time_not_only_frames(tmp_path):
    w = _worker(tmp_path, _cfg(identity_track_max_age_s=1.0))
    tid1 = w._track_for("21", (100, 100, 160, 160), 10, ts=1000.0)
    # Muchos frames después, pero < 1 s real: la pista sigue viva en el centro.
    tid2 = w._track_for("21", (100, 100, 160, 160), 500, ts=1000.5)
    assert tid2 == tid1
    # Más de 1 s real y fuera de la ventana de frames: pista nueva.
    tid3 = w._track_for("21", (100, 100, 160, 160), 900, ts=1010.0)
    assert tid3 != tid1
