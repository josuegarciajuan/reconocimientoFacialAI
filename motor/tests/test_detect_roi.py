"""Tests de la detección en ROI nativo — motor/tests/test_detect_roi.py.

``analyze_low``/``analyze_high`` se inyectan y devuelven caras en coordenadas
del RECORTE; se comprueba que bbox/kps vuelven a coordenadas NATIVAS, que el
embedding se conserva, que sin zonas ``ready`` se analiza el frame completo y
que la exploración cada N también usa el frame completo.
"""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.face_zones import FaceZoneModel
from motor.core.model import Face
from motor.core.pipeline_contracts import FrameCandidate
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
    cfg.facezone_enabled = True
    cfg.facezone_min_faces = 50
    cfg.facezone_min_hours = 3
    cfg.facezone_explore_every = 10
    cfg.facezone_upscale_max = 2.5
    cfg.facezone_max_zones = 3
    cfg.facezone_target_side_px = 64.0
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _modelo_ready(n=60) -> FaceZoneModel:
    """Modelo listo con UNA zona compacta en el centro (0.5, 0.5)."""
    m = FaceZoneModel(camera_id="17", grid_w=8, grid_h=6)
    for i in range(n):
        m.add_face(0.5, 0.5, 0.02, hora=8 + i % 3)
    return m


def _face_crop(bbox=(10, 10, 60, 60), score=0.95):
    emb = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    kps = np.asarray([[10, 10], [40, 10], [25, 25], [10, 40], [40, 40]],
                     dtype=np.float32)
    return Face(bbox=bbox, det_score=score, embedding=emb, pose=(0.0, 0.0, 0.0),
                kps=kps)


def _worker(tmp_path, *, model=None, cfg=None, low=None, high=None):
    shapes = {"low": [], "high": []}

    def _low(img):
        shapes["low"].append(img.shape)
        return [] if low is None else list(low(img))

    def _high(img):
        shapes["high"].append(img.shape)
        return [] if high is None else list(high(img))

    w = InferenceWorker(
        broker=type("B", (), {"pop": lambda self: None, "pending": lambda self: 0})(),
        supervisor=type("S", (), {"complete_with": lambda self, r, c: None})(),
        buffer_for=lambda c: None, release=lambda c: None,
        store=FakeStore(), cfg=cfg or _cfg(), sink=None,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_low_fn=_low, analyze_high_fn=_high,
        decode_fn=lambda j: j, crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
        facezones_for=(lambda cam: model) if model is not None else None,
    )
    return w, shapes


def _zona_px(model, img_shape):
    h, w = img_shape[:2]
    (z,) = model.zones()
    x1 = int(round(max(0.0, min(1.0, z[0])) * w))
    y1 = int(round(max(0.0, min(1.0, z[1])) * h))
    x2 = int(round(max(0.0, min(1.0, z[2])) * w))
    y2 = int(round(max(0.0, min(1.0, z[3])) * h))
    return z, x1, y1, x2, y2


def test_roi_mapea_bbox_y_kps_a_nativo(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = _modelo_ready()
    face = _face_crop()
    w, shapes = _worker(tmp_path, model=model, low=lambda _img: [face])

    out = w._detect(img, "17")
    assert len(out) == 1
    mapped = out[0]

    _, x1, y1, x2, y2 = _zona_px(model, img.shape)
    # El recorte se amplió: analyze_low recibió una imagen mayor que el recorte.
    crop_h, crop_w = shapes["low"][0][:2]
    assert crop_w > (x2 - x1) and crop_h > (y2 - y1)
    factor = crop_w / float(x2 - x1)

    # bbox nativo = offset + bbox_del_recorte / factor
    assert abs(mapped.bbox[0] - round(x1 + 10 / factor)) <= 1
    assert abs(mapped.bbox[1] - round(y1 + 10 / factor)) <= 1
    assert abs(mapped.bbox[2] - round(x1 + 60 / factor)) <= 1
    assert abs(mapped.bbox[3] - round(y1 + 60 / factor)) <= 1
    # kps nativo
    assert abs(mapped.kps[0][0] - (x1 + 10 / factor)) <= 1.0
    assert abs(mapped.kps[0][1] - (y1 + 10 / factor)) <= 1.0
    # El embedding se conserva TAL CUAL (se calculó sobre el recorte ampliado).
    assert mapped.embedding is face.embedding
    assert w.detect_roi == 1


def test_sin_zonas_ready_usa_frame_completo(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = FaceZoneModel(camera_id="17", grid_w=8, grid_h=6)  # sin datos
    w, shapes = _worker(tmp_path, model=model, low=lambda _img: [])
    w._detect(img, "17")
    assert tuple(shapes["low"][0][:2]) == (360, 640)
    assert w.detect_roi == 0


def test_zonas_no_ready_usa_frame_completo(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = FaceZoneModel(camera_id="17", grid_w=8, grid_h=6)
    for _ in range(5):                     # pocas caras: no ready
        model.add_face(0.5, 0.5, 0.02, hora=8)
    w, shapes = _worker(tmp_path, model=model, low=lambda _img: [])
    w._detect(img, "17")
    assert tuple(shapes["low"][0][:2]) == (360, 640)


def test_exploracion_cada_n_usa_frame_completo(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = _modelo_ready()
    cfg = _cfg(facezone_explore_every=2)
    w, shapes = _worker(tmp_path, model=model, cfg=cfg, low=lambda _img: [])

    w._detect(img, "17")                  # n=1: ROI
    w._detect(img, "17")                  # n=2: exploración -> completo
    w._detect(img, "17")                  # n=3: ROI

    assert tuple(shapes["low"][0][:2]) != (360, 640)
    assert tuple(shapes["low"][1][:2]) == (360, 640)
    assert tuple(shapes["low"][2][:2]) != (360, 640)
    assert w.detect_roi == 2


def test_roi_con_movimiento_dentro_de_la_zona(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = _modelo_ready()
    w, shapes = _worker(tmp_path, model=model, low=lambda _img: [])
    w._detect(img, "17", roi=(0.45, 0.40, 0.60, 0.60))
    assert tuple(shapes["low"][0][:2]) != (360, 640)


def test_movimiento_fuera_de_las_zonas_usa_frame_completo(tmp_path):
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = _modelo_ready()             # zona en el centro
    w, shapes = _worker(tmp_path, model=model, low=lambda _img: [])
    w._detect(img, "17", roi=(0.0, 0.0, 0.10, 0.10))   # esquina opuesta
    assert tuple(shapes["low"][0][:2]) == (360, 640)
    assert w.detect_roi == 0


def test_escalada_usa_el_recorte_de_la_cara(tmp_path):
    """A1 (spec 34): el escalado ya no analiza el frame completo a 1280.

    Con una cara pequeña, la segunda pasada se hace sobre un recorte suyo a
    `analyze_low` (640). `analyze_high` no debe llamarse en el caso normal.
    """
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    model = _modelo_ready()
    small = _face_crop(bbox=(10, 10, 30, 30), score=0.9)   # lado < escalate
    w, shapes = _worker(
        tmp_path, model=model, low=lambda _img: [small],
        high=lambda _img: (_ for _ in ()).throw(
            AssertionError("no debe usar el frame completo")))
    out = w._detect(img, "17")
    assert w.high_calls == 0
    # 1ª pasada: recorte de zona; 2ª: recorte de la cara (escalado).
    assert len(shapes["low"]) == 2
    assert w.crop_escalations == 1
    assert len(out) >= 1
    # y todo mapeado a nativo (dentro del frame)
    for f in out:
        assert 0 <= f.bbox[0] < 640 and 0 <= f.bbox[2] <= 640


# --------------------------------------------------- contrato FrameCandidate

def test_frame_candidate_roi_ida_y_vuelta():
    c = FrameCandidate(candidate_id="e:c", event_id="e", local_id=1,
                       camera_id="17", frame_idx=3, frame_ts=1000.0,
                       bucket_idx=0, roi=(0.1, 0.2, 0.3, 0.4))
    d = c.to_dict()
    assert d["roi"] == [0.1, 0.2, 0.3, 0.4]
    assert FrameCandidate.from_dict(d).roi == (0.1, 0.2, 0.3, 0.4)


def test_frame_candidate_sin_roi_compatible():
    d = {"candidate_id": "e:c", "event_id": "e", "local_id": 1,
         "camera_id": "17", "frame_idx": 0, "frame_ts": 1.0, "bucket_idx": 0}
    c = FrameCandidate.from_dict(d)
    assert c.roi is None and c.to_dict()["roi"] is None
