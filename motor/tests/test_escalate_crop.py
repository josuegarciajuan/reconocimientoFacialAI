"""Tests del escalado sobre el RECORTE de la cara — spec 34, A1.

Comprueban, sin modelos reales:
- que el bbox de la segunda pasada vuelve a coordenadas NATIVAS correctas;
- que la fusión deduplica por IoU (no duplica la misma cara);
- que un recorte no viable cae a `analyze_high` (red de seguridad);
- que en el caso normal NO se llama a `analyze_high`.
"""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.model import Face
from motor.stream_inference_worker import InferenceWorker


class FakeStore:
    def persons(self):
        return []

    def person(self, cod):
        return {"encodings": [], "poses": [None]}

    def person_encodings(self, cod):
        return None

    def add(self, *a, **k):
        pass


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.facezone_enabled = False       # frame completo: se prueba _two_stage
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _face(bbox, score=0.9, emb=(1.0, 0.0, 0.0, 0.0)) -> Face:
    return Face(bbox=tuple(int(v) for v in bbox), det_score=float(score),
                embedding=np.asarray(emb, dtype=np.float32),
                pose=(0.0, 0.0, 0.0))


def _worker(store=None, cfg=None, low=None, high=None):
    calls = {"low": [], "high": []}

    def _low(img):
        calls["low"].append(img.shape[:2])
        return [] if low is None else list(low(img))

    def _high(img):
        calls["high"].append(img.shape[:2])
        return [] if high is None else list(high(img))

    w = InferenceWorker(
        broker=type("B", (), {"pop": lambda self: None, "pending": lambda self: 0})(),
        supervisor=type("S", (), {"complete_with": lambda self, r, c: None})(),
        buffer_for=lambda c: None, release=lambda c: None,
        store=store or FakeStore(), cfg=cfg or _cfg(), sink=None,
        generation="g1", local_id=1, review_root="/tmp",
        analyze_low_fn=_low, analyze_high_fn=_high,
        decode_fn=lambda j: j, crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
    )
    return w, calls


def _crop_face_centrada(img, score=0.95, emb=(0.0, 1.0, 0.0, 0.0),
                        frac=0.3) -> Face:
    """Cara en el CENTRO de la imagen recibida (para probar el mapeo).

    El recorte se construye simétrico alrededor del centro de la cara, así que
    su centro mapea exactamente al centro de la cara original.
    """
    h, w = img.shape[:2]
    half = max(4, int(round(min(h, w) * frac / 2.0)))
    return _face((w // 2 - half, h // 2 - half,
                  w // 2 + half, h // 2 + half), score=score, emb=emb)


# --------------------------------------------------------------------------
# 1) Mapeo a coordenadas nativas
# --------------------------------------------------------------------------

def test_escalado_mapea_a_coordenadas_nativas():
    img = np.zeros((480, 800, 3), dtype=np.uint8)
    full_shape = img.shape[:2]
    original = _face((320, 190, 350, 220), score=0.5)      # lado 30, score bajo

    def low(image):
        if image.shape[:2] == full_shape:
            return [original]
        return [_crop_face_centrada(image)]                # cara del recorte

    def high(_image):
        raise AssertionError("no debe escalar sobre el frame completo")

    w, calls = _worker(low=low, high=high)
    out = w._detect(img, "17")

    assert w.high_calls == 0
    assert w.crop_escalations == 1
    assert len(calls["low"]) == 2                          # frame + recorte
    assert w.low_calls == 2
    assert len(out) == 1

    cx = (out[0].bbox[0] + out[0].bbox[2]) / 2.0
    cy = (out[0].bbox[1] + out[0].bbox[3]) / 2.0
    # centro original de la cara: (335, 205); tolerancia ±2 px por redondeos
    assert abs(cx - 335.0) <= 2.0
    assert abs(cy - 205.0) <= 2.0
    # el embedding que sobrevive es el del RECORTE (mayor det_score)
    assert out[0].det_score == 0.95
    assert np.allclose(out[0].embedding, [0.0, 1.0, 0.0, 0.0])


# --------------------------------------------------------------------------
# 2) Deduplicado por IoU
# --------------------------------------------------------------------------

def test_fusion_deduplica_por_iou():
    img = np.zeros((480, 800, 3), dtype=np.uint8)
    full_shape = img.shape[:2]
    pequena = _face((100, 100, 130, 130), score=0.5)        # escala
    otra = _face((500, 100, 600, 200), score=0.9,
                 emb=(0.0, 0.0, 1.0, 0.0))                  # no escala

    def low(image):
        if image.shape[:2] == full_shape:
            return [pequena, otra]
        return [_crop_face_centrada(image, score=0.95)]

    w, _calls = _worker(low=low,
                        high=lambda _i: (_ for _ in ()).throw(
                            AssertionError("no debe usar high")))
    out = w._detect(img, "17")

    # dos caras reales -> dos detecciones (la pequeña NO se duplica)
    assert len(out) == 2
    assert sum(1 for f in out if f.det_score == 0.95) == 1
    assert any(f.bbox == otra.bbox for f in out)


# --------------------------------------------------------------------------
# 3) Red de seguridad: recorte degenerado -> analyze_high
# --------------------------------------------------------------------------

def test_recorte_degenerado_cae_a_analyze_high():
    img = np.zeros((480, 800, 3), dtype=np.uint8)
    # bbox de ancho 0: el recorte no es viable
    degenerada = _face((100, 100, 100, 160), score=0.5)
    rescatada = _face((90, 90, 170, 170), score=0.99)

    w, calls = _worker(low=lambda _i: [degenerada],
                       high=lambda _i: [rescatada])
    out = w._detect(img, "17")

    assert w.high_calls == 1
    assert w.crop_escalations == 0
    assert len(calls["high"]) == 1
    assert calls["high"][0] == (480, 800)                  # frame completo
    assert len(out) == 1 and out[0].bbox == rescatada.bbox


# --------------------------------------------------------------------------
# 4) Caso normal: no se llama a analyze_high
# --------------------------------------------------------------------------

def test_caso_normal_no_llama_a_analyze_high():
    img = np.zeros((480, 800, 3), dtype=np.uint8)
    full_shape = img.shape[:2]

    def low(image):
        if image.shape[:2] == full_shape:
            return [_face((320, 190, 350, 220), score=0.5)]
        return [_crop_face_centrada(image)]

    w, calls = _worker(low=low,
                       high=lambda _i: (_ for _ in ()).throw(
                           AssertionError("no debe usar high")))
    w._detect(img, "17")
    assert w.high_calls == 0
    assert calls["high"] == []


# --------------------------------------------------------------------------
# 5) Sin caras se conserva el escalado cada N negativas sobre el frame
# --------------------------------------------------------------------------

def test_sin_caras_escala_cada_n_sobre_el_frame():
    img = np.zeros((480, 800, 3), dtype=np.uint8)
    w, calls = _worker(low=lambda _i: [], high=lambda _i: [],
                       cfg=_cfg())
    w.escalate_every_negatives = 2
    w._detect(img, "17")
    w._detect(img, "17")
    assert w.high_calls == 1
    assert w.low_negatives == 2
    assert calls["high"][0] == (480, 800)
