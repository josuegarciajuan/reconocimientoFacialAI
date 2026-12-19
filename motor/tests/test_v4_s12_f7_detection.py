"""Tests V4/S12 — detección adicional F7: regiones, recorte nativo, mosaicos.

Cubre los escenarios de S12: una cara grande y dos pequeñas, tres próximas,
cruce, borde de mosaico, parciales, carteles/falso positivo, cámara sin zonas,
varias zonas, ROI de movimiento como indicio (no persona), gobernador que
deniega, un recorte nativo por evento, no repetir búsqueda equivalente,
terminar al resolver/agotar presupuesto y distribución por tamaño de cara.
"""
from __future__ import annotations

import dataclasses
import threading
import time
import types

import cv2
import numpy as np
import pytest

from motor.core.config import Config
from motor.core.face_body_association import (
    Region, associate_faces_to_regions, pending_search_regions,
    select_person_regions)
from motor.core.face_zones import FaceZoneModel
from motor.core.model import Face
from motor.core.multiscale_detector import (
    MultiscaleConfig, SIZE_BUCKET_LABELS, StagedMultiscalePipeline,
    add_size_hist, face_size_bucket, merge_detections, new_faces,
    run_tiled_detection)
from motor.stream_inference_worker import InferenceWorker


@dataclasses.dataclass
class FakeFace:
    bbox: tuple
    det_score: float = 0.9
    kps: object = None
    landmarks: object = None
    embedding: object = None


def _img(w=640, h=480, bg=20):
    return np.full((h, w, 3), int(bg), dtype=np.uint8)


def _rect(img, x, y, w, h, val=255):
    img[y:y + h, x:x + w] = int(val)
    return img


def _contour_detector(min_rel_side=0.0, calls=None):
    """Detector sintético: cada rectángulo blanco es una 'cara'."""
    def _detect(im):
        arr = np.asarray(im)
        if calls is not None:
            calls.append(arr.shape[:2])
        if arr.ndim < 2 or arr.size == 0:
            return []
        gray = (cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
                if arr.ndim == 3 else arr)
        _, mask = cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY)
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        h_in, w_in = arr.shape[:2]
        ref = float(max(h_in, w_in, 1))
        out = []
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if w < 4 or h < 4:
                continue
            if max(w, h) / ref < float(min_rel_side):
                continue
            out.append(FakeFace(
                bbox=(int(x), int(y), int(x + w), int(y + h)),
                det_score=float(min(0.99, 0.5 + (w * h) / 20000.0))))
        return out
    return _detect


def _unit():
    return np.asarray([1.0, 0.0, 0.0], dtype=np.float32)


class _Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t


class _Broker:
    def __init__(self, items=()):
        self.items = list(items)
        self.completed = []

    def pop_with_meta(self):
        return (self.items.pop(0), 0.0) if self.items else (None, 0.0)

    def pop(self):
        return self.pop_with_meta()[0]

    def complete(self, c, result=None, post_failure=False):
        self.completed.append(c.candidate_id)

    def complete_with(self, release, c, result=None, post_failure=False):
        self.completed.append(c.candidate_id)
        release(c)

    def pending(self):
        return len(self.items)


class _Sup:
    def __init__(self):
        self.completed = []

    def complete_with(self, release, candidate, result=None,
                      post_failure=False):
        self.completed.append(candidate.candidate_id)
        release(candidate)


class _Store:
    def persons(self):
        return ["P1"]

    def person(self, cod):
        return {"encodings": [_unit()], "poses": [None]}

    def person_encodings(self, cod):
        return np.asarray([_unit()], dtype=np.float32)

    def add(self, *a, **k):
        pass


class _Sink:
    def __init__(self):
        self.calls = []

    def is_applied(self, key):
        return False

    def apply(self, d):
        self.calls.append(d)
        return "applied"


def _cand(cid, event="evt", cam="17", idx=1, ts=1000.0, roi=None,
          bodies=()):
    from motor.core.pipeline_contracts import FrameCandidate
    body_tracks = tuple(
        (dict(b) if isinstance(b, dict)
         else {"track_key": f"b{i}", "bbox": list(b)})
        for i, b in enumerate(bodies))
    return FrameCandidate(
        candidate_id=cid, event_id=event, local_id=1, camera_id=cam,
        frame_idx=idx, frame_ts=ts, bucket_idx=0, body_tracks=body_tracks,
        roi=tuple(roi) if roi is not None else None,
        motion_ratio=0.2 if (roi is not None or bodies) else 0.0)


def _cfg(**kw):
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 1
    cfg.stream_hq_enabled = False
    cfg.busto_enabled = False
    cfg.consolidation_enqueue = False
    cfg.object_registry_suppress = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _worker(items=(), *, analyze_low=None, cfg=None, sink=None,
            start=False, decode_img=None, det_size_low=(640, 640)):
    from motor.core.identity_service import AutonomousIdentityService
    cfg = cfg or _cfg()
    store = _Store()
    identity = AutonomousIdentityService(store, cfg)
    w = InferenceWorker(
        broker=_Broker(items), supervisor=_Sup(),
        buffer_for=lambda c: types.SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=cfg,
        sink=sink or _Sink(), identity=identity,
        generation="g1", local_id=1, review_root="/tmp/opencode",
        det_size_low=det_size_low, det_size_high=(1280, 1280),
        analyze_low_fn=analyze_low or (lambda img: []),
        analyze_high_fn=lambda img: [],
        decode_fn=lambda j: decode_img, crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes", clock=_Clock(),
        max_frame_age_s=0.0)
    if start:
        w._start_optional()
    return w


# ---------------------------------------------------------------- regiones

def test_s12_una_grande_y_dos_pequenas_una_cara_no_resuelve_otras_regiones():
    img = _img(960, 540)
    _rect(img, 300, 100, 120, 120)    # grande
    _rect(img, 90, 300, 20, 20)       # pequeña 1
    _rect(img, 700, 400, 24, 24)      # pequeña 2
    grande = FakeFace((300, 100, 420, 220), 0.9)
    regs = [
        Region(bbox=(290 / 960, 90 / 540, 430 / 960, 230 / 540),
               kind="body", track_key="grande"),
        Region(bbox=(70 / 960, 280 / 540, 140 / 960, 340 / 540),
               kind="body", track_key="p1"),
        Region(bbox=(680 / 960, 380 / 540, 750 / 960, 450 / 540),
               kind="body", track_key="p2"),
    ]
    assoc = associate_faces_to_regions([grande], regs, (540, 960))
    assert len(assoc.region_face) == 1
    assert {r.track_key for r in assoc.unresolved} == {"p1", "p2"}

    # El worker solo propone las regiones pendientes con indicios (no la ya
    # resuelta por la cara grande).
    w = _worker()
    pend = w._pending_extra_regions(
        _cand("c", bodies=[{"track_key": r.track_key, "bbox": r.bbox}
                           for r in regs]), [grande], (540, 960))
    assert {r.track_key for r in pend} == {"p1", "p2"}

    det = _contour_detector(min_rel_side=0.02)
    cfg = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=[grande], regions=pend)
    assert len(res.faces) == 3
    assert not res.unresolved_after
    assert "multiscale" in res.stages_skipped
    assert "adaptive" in res.stages_skipped


def test_s12_roi_movimiento_no_equivale_persona_y_solo_indicio():
    shape = (400, 400)
    roi = (0.2, 0.2, 0.6, 0.6)
    # Sin movimiento observado el ROI no es indicio ni persona.
    assert pending_search_regions(None, roi, shape, faces=(),
                                  motion_ratio=0.0) == []
    # Con movimiento es solo una región de búsqueda (kind=motion).
    pend = pending_search_regions(None, roi, shape, faces=(),
                                  motion_ratio=1.0)
    assert len(pend) == 1 and pend[0].kind == "motion"
    # Si una cara ya cae dentro del ROI, no queda pendiente.
    face = FakeFace((100, 100, 160, 160))
    assert pending_search_regions(None, roi, shape, faces=(face,),
                                  motion_ratio=1.0) == []
    # Con cuerpos fiables, el ROI de movimiento no se usa.
    bodies = [{"bbox": [0.1, 0.1, 0.4, 0.9]}]
    regs = pending_search_regions(bodies, roi, shape, faces=(),
                                  motion_ratio=1.0)
    assert len(regs) == 1 and regs[0].kind == "body"
    assert select_person_regions(bodies, roi, shape)[0].kind == "body"
    # Área degenerada/ruido diminuto no es indicio.
    assert pending_search_regions(None, (0.5, 0.5, 0.505, 0.505), shape,
                                  faces=(), motion_ratio=1.0) == []


def test_s12_cartel_falso_positivo_y_presupuesto_agotado():
    img = _img(800, 500)
    _rect(img, 400, 250, 30, 42)  # "cartel": no hay cara detectable
    cand = _cand("c", bodies=[(0.45, 0.4, 0.58, 0.7)])
    det = _contour_detector(min_rel_side=0.5)  # no ve nada en el recorte
    calls = []

    def _det(im):
        calls.append(im.shape[:2])
        return det(im)

    cfg = MultiscaleConfig(enabled=True, small_px=80, tile_trigger_px=400,
                           max_tiles=4)
    # Presupuesto: solo permite la primera llamada (recorte nativo); al
    # agotarse, termina sin inventar caras ni seguir gastando.
    vistos = []

    def budget(p):
        vistos.append(p)
        return len(vistos) <= 1

    w = _worker()
    from motor.core.multiscale_detector import detect_region, search_signature
    target = pending_search_regions(
        cand.body_tracks, cand.roi, (500, 800), faces=(), motion_ratio=0.2)[0]
    got, called = detect_region(img, _det, target, cfg, upscale=False)
    assert called and got == []
    res = StagedMultiscalePipeline(
        _det, cfg, budget=budget).run(
        img, initial_faces=[], regions=[target],
        pre_searched={search_signature(target, upscale=False,
                                       preprocess=False)})
    assert res.faces == []
    assert len(calls) <= 2  # nativo + como mucho una etapa más denegada


# ---------------------------------------------------------------- mosaicos

def test_s12_mosaico_20_borde_y_vecinas_no_suprimidas():
    img = _img(600, 300)
    # Tres personas próximas; la central cruza el borde del mosaico.
    _rect(img, 150, 80, 40, 40)
    _rect(img, 196, 80, 40, 40)
    _rect(img, 242, 80, 40, 40)
    det = _contour_detector()
    cfg = MultiscaleConfig(enabled=True, tile_rows=1, tile_cols=2,
                           overlap=0.20, max_tiles=2, tile_trigger_px=100)
    faces, used, calls, dups = run_tiled_detection(img, det, cfg)
    assert used == 2 and calls == 2
    assert len(faces) == 3, "las caras vecinas no deben fusionarse"
    xs = sorted((f.bbox[0], f.bbox[2]) for f in faces)
    assert abs(xs[0][0] - 150) <= 2 and abs(xs[1][0] - 196) <= 2
    assert abs(xs[2][0] - 242) <= 2

    # Duplicado real (mismo rostro en dos mosaicos) sí se fusiona; dos caras
    # vecinas con centros cercanos pero poco solapamiento NO.
    dup_a = FakeFace((100, 100, 140, 140), 0.8)
    dup_b = FakeFace((102, 101, 141, 140), 0.9)
    assert len(merge_detections([dup_a, dup_b])) == 1
    vec1 = FakeFace((100, 100, 140, 140), 0.8)
    vec2 = FakeFace((125, 100, 165, 140), 0.8)
    assert len(merge_detections([vec1, vec2])) == 2


def test_s12_termina_al_resolver_y_no_repite_region_equivalente():
    img = _img(480, 360)
    _rect(img, 320, 150, 50, 50)
    calls = []
    det = _contour_detector(min_rel_side=0.02, calls=calls)
    # Misma caja como movimiento y cuerpo: solo se busca una vez (no repetir
    # búsqueda corporal y de movimiento equivalente).
    bbox = (290 / 480, 120 / 360, 400 / 480, 240 / 360)
    regs = [Region(bbox=bbox, kind="motion", track_key="m"),
            Region(bbox=bbox, kind="body", track_key="b")]
    cfg = MultiscaleConfig(
        enabled=True, small_px=10, tile_trigger_px=9999,
        stages=("motion", "body", "multiscale"))
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=[], regions=regs)
    assert len(res.faces) == 1
    assert len(calls) == 1, "la búsqueda corporal equivalente no se repite"
    assert res.repeated_skipped >= 1
    assert "adaptive" in res.stages_skipped


# ---------------------------------------------------------------- integración

def test_s12_B_no_hace_F7_y_C_una_vez_por_evento(monkeypatch):
    cfg_ms = MultiscaleConfig(enabled=True, small_px=80, tile_trigger_px=400)
    cfg = _cfg()
    # Parchear la config cacheada del worker para el test.
    img = _img(800, 500)
    _rect(img, 100, 100, 140, 140)   # grande (la ve B)
    _rect(img, 500, 300, 24, 24)     # pequeña pendiente (la busca C)
    calls = {"n": 0}

    def analyze_low(im):
        calls["n"] += 1
        return _contour_detector(min_rel_side=0.12)(im)

    cand = _cand("c1", event="e1", idx=1,
                 bodies=[(80 / 800, 80 / 500, 300 / 800, 300 / 500),
                         (480 / 800, 280 / 500, 560 / 800, 360 / 500)])
    w = _worker([cand], analyze_low=analyze_low, cfg=cfg, decode_img=img)
    w.multiscale_config = cfg_ms
    w.multiscale_budget_ok = None
    w.resource_governor = None

    # Bloquear el hilo C antes de ejecutar la búsqueda para comprobar que B
    # termina sin esperar el trabajo adicional.
    gate = threading.Event()
    entered = threading.Event()
    orig_dispatch = w._optional_dispatch

    def slow_dispatch(msg):
        if msg.kind == "extra_search":
            entered.set()
            gate.wait(timeout=5.0)
        return orig_dispatch(msg)

    w._optional_dispatch = slow_dispatch
    w._start_optional()
    t0 = time.monotonic()
    w.process_once()
    assert time.monotonic() - t0 < 0.5
    assert calls["n"] == 1, "B solo hace la detección inicial"
    assert entered.wait(timeout=2.0)

    # Segundo candidato del MISMO evento: no se encola otra búsqueda.
    cand2 = dataclasses.replace(cand, candidate_id="c2", frame_idx=2)
    w._enqueue_extra_search(cand2, img)
    assert w.optional_extra_skipped >= 1

    gate.set()
    deadline = time.time() + 3.0
    while time.time() < deadline and w.optional_extra_faces < 1:
        time.sleep(0.01)
    assert w.multiscale_native_crops >= 1
    assert w.multiscale_calls >= 1  # C extra (B usa low_calls)
    assert w.low_calls >= 1
    assert calls["n"] >= 2
    w.shutdown()


def test_s12_gobernador_deniega_extra_y_cuenta_denegadas():
    img = _img(400, 300)
    _rect(img, 100, 100, 40, 40)
    cand = _cand("c", bodies=[(0.2, 0.25, 0.45, 0.6)])
    cfg_ms = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)

    class _Gov:
        def permite_prioridad(self, p):
            return False

    w = _worker()
    w.multiscale_config = cfg_ms
    w.multiscale_budget_ok = None
    w.resource_governor = _Gov()
    w.analyze_low = lambda im: (_ for _ in ()).throw(
        AssertionError("no debe llamar al detector si el governor deniega"))
    out = w._detect_multiscale_staged(img, cand, [])
    assert out == []
    assert w.multiscale_calls == 0
    assert w.multiscale_denied >= 1

    # En C (F7) el recorte nativo también respeta la denegación.
    w2 = _worker()
    w2.multiscale_config = cfg_ms
    w2.resource_governor = _Gov()
    w2.analyze_low = lambda im: (_ for _ in ()).throw(
        AssertionError("no debe llamar al detector si el governor deniega"))
    new = w2._extra_f7_search(
        _cand("c", bodies=[(0.2, 0.25, 0.45, 0.6)]), img, (), (),
        cfg_ms)
    assert new == []
    assert w2.optional_extra_denied >= 1
    assert w2.multiscale_calls == 0


def test_s12_camara_sin_zonas_y_varias_zonas_indicadas():
    def _face_crop(bbox=(10, 10, 80, 80)):
        return Face(bbox=bbox, det_score=0.95, embedding=_unit(),
                    pose=(0.0, 0.0, 0.0))

    # Cámara sin zonas: frame completo, sin error.
    img = _img(640, 360)
    shapes = []
    w = _worker(analyze_low=lambda im: shapes.append(im.shape[:2]) or [],
                decode_img=img)
    w.facezones_for = None
    assert w._detect(img, "17") == []
    assert shapes == [(360, 640)]

    # Dos zonas listas y ROI que solapa ambas: se buscan las dos y se mapean
    # caras distintas a coordenadas nativas (una cara no resuelve la otra).
    model = FaceZoneModel(camera_id="17", grid_w=8, grid_h=6)
    for i in range(60):
        model.add_face(0.15, 0.5, 0.02, hora=8 + i % 3)
        model.add_face(0.85, 0.5, 0.02, hora=8 + i % 3)
    assert len(model.zones()) >= 2
    shapes2 = []

    def low2(im):
        shapes2.append(im.shape[:2])
        return [_face_crop((10, 10, 80, 80))]

    w2 = _worker(analyze_low=low2, decode_img=img)
    w2.facezones_for = lambda cam: model
    out = w2._detect(img, "17", roi=(0.0, 0.2, 1.0, 0.8))
    assert len(shapes2) == 2, "debe buscar cada zona indicada"
    assert len(out) == 2
    assert out[0].bbox != out[1].bbox


def test_s12_histogramas_nativos_y_entrada_efectiva():
    sides = [10, 16, 20, 24, 39, 40, 55, 56, 100]
    hist = add_size_hist({}, sides)
    assert tuple(hist.keys()) == SIZE_BUCKET_LABELS
    assert hist == {"<16": 1, "16-23": 2, "24-39": 2,
                    "40-55": 2, ">=56": 2}
    assert face_size_bucket(15.9) == "<16"
    assert face_size_bucket(16) == "16-23"
    assert face_size_bucket(24) == "24-39"
    assert face_size_bucket(40) == "40-55"
    assert face_size_bucket(56) == ">=56"

    w = _worker()
    faces = [FakeFace((0, 0, s, s)) for s in (10, 20, 30, 45, 60)]
    w._record_native_sizes(faces)
    assert w.multiscale_face_sizes_native == {
        "<16": 1, "16-23": 1, "24-39": 1, "40-55": 1, ">=56": 1}
    # Frame 1920x1080 con det_size_low=640: factor 1/3 en la entrada efectiva.
    w._record_effective_sizes_raw(faces, (1080, 1920, 3))
    assert w.multiscale_face_sizes_effective["<16"] >= 4
    assert w.multiscale_face_sizes_effective[">=56"] == 0
