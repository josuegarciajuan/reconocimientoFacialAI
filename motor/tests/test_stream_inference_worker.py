"""Tests del consumidor de inferencia (sin modelo ni RTSP)."""
from __future__ import annotations

import dataclasses
import os
import time
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import (
    InferenceWorker,
    album_filename,
    file_publisher,
)


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


class FakeStore:
    def __init__(self, persons=None):
        self._p = dict(persons or {"P1": [_unit([1, 0, 0, 0])]})
        self.added = []

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self.added.append((cod, len(encodings)))
        self._p.setdefault(cod, [])
        self._p[cod].extend([np.asarray(e, dtype=np.float32) for e in encodings])


class FakeBroker:
    def __init__(self, items):
        self.items = list(items)
        self.completed = []

    def pop(self):
        return self.items.pop(0) if self.items else None

    def complete(self, c):
        self.completed.append(c.candidate_id)

    def pending(self):
        return len(self.items)


class FakeSupervisor:
    def __init__(self):
        self.completed = []

    def complete_with(self, release, candidate):
        self.completed.append(candidate.candidate_id)
        release(candidate)


class FakeSink:
    def __init__(self, status="applied"):
        self.calls = []
        self.status = status

    def apply(self, d):
        self.calls.append(d)
        return self.status


class FakeReview:
    """Solo comprueba que NO se escribe nada en la bandeja."""

    def __init__(self):
        self.items = []

    def upsert(self, obs):
        self.items.append(obs)
        return (None, "created")


def _cand(cid="evt:c0", frame_idx=0, event_id="evt"):
    return FrameCandidate(candidate_id=cid, event_id=event_id, local_id=1,
                          camera_id="17", frame_idx=frame_idx, frame_ts=time.time(),
                          bucket_idx=0)


@dataclasses.dataclass
class FakeFace:
    embedding: list
    bbox: tuple = (0, 0, 400, 400)
    det_score: float = 0.9


def _cfg(**kw):
    cfg = Config()
    # Estos tests validan la lógica de identidad: sin la evidencia extra
    # `sin_rostro` en el sink (tiene su propio test).
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0     # los tests usan imágenes sintéticas
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 2
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _worker(tmp_path, *, faces, sink=None, review=None, analyze_error=False,
            store=None, cfg=None, codes=None):
    broker = FakeBroker([_cand()])
    sup = FakeSupervisor()
    released = []
    cfg = cfg or _cfg()
    store = store or FakeStore()
    it = iter(list(codes or ["NUEVA1", "NUEVA2", "NUEVA3"]))
    identity = AutonomousIdentityService(store, cfg, code_factory=lambda: next(it))

    def analyze(_img):
        if analyze_error:
            raise RuntimeError("modelo caído")
        return faces

    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: released.append(c.candidate_id),
        store=store, cfg=cfg, sink=sink, review_store=review,
        identity=identity, generation="g1", local_id=1,
        review_root=str(tmp_path),
        analyze_fn=analyze,
        decode_fn=lambda j: "img",
        crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes",
    )
    w._released = released  # type: ignore[attr-defined]
    return w, broker, sup


def test_match_publishes_and_releases(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([1, 0, 0, 0]))],
                             sink=sink, review=review)
    assert w.process_once() == 1
    assert len(sink.calls) == 1
    assert sink.calls[0]["person"] == "P1"
    assert sink.calls[0]["generation"] == "g1"
    assert review.items == []
    assert sup.completed == ["evt:c0"]
    assert w.matches == 1


def test_unknown_never_writes_review(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([0, 1, 0, 0]))],
                             sink=sink, review=review)
    w.process_once()
    assert review.items == []
    assert not os.path.isdir(os.path.join(str(tmp_path), "motor", "revision"))
    # La primera observación queda en sesión, sin publicar.
    assert sink.calls == [] and w.deferred == 1


def test_second_compatible_observation_creates_identity(tmp_path):
    sink = FakeSink()
    store = FakeStore({"P1": [_unit([1, 0, 0, 0])]})
    face = FakeFace(_unit([0, 1, 0, 0]))
    broker = FakeBroker([_cand("evt:c0", 0), _cand("evt:c1", 1)])
    w = InferenceWorker(
        broker=broker, supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=_cfg(), sink=sink,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
    )
    w.process_once()
    assert sink.calls == []
    w.process_once()
    assert len(sink.calls) == 1
    assert sink.calls[0]["verdict"] == "provisional"
    assert w.provisional == 1
    assert store.added and store.added[-1][0] == sink.calls[0]["person"]


def test_after_provisional_next_sighting_matches_same_identity(tmp_path):
    sink = FakeSink()
    store = FakeStore({"P1": [_unit([1, 0, 0, 0])]})
    face = FakeFace(_unit([0, 1, 0, 0]))
    broker = FakeBroker([_cand("evt:c0", 0), _cand("evt:c1", 1),
                         _cand("evt:c2", 2)])
    w = InferenceWorker(
        broker=broker, supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=_cfg(), sink=sink,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
    )
    w.process_once()   # defer (1 observación)
    w.process_once()   # provisional + alta en galería
    w.process_once()   # ya está en galería -> match con la MISMA identidad
    assert len(sink.calls) == 2
    assert sink.calls[0]["person"] == sink.calls[1]["person"]
    assert sink.calls[0]["verdict"] == "provisional"
    assert sink.calls[1]["verdict"] == "match"
    assert w.provisional == 1 and w.matches == 1


def test_no_faces_completes_candidate(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[], sink=sink, review=review)
    assert w.process_once() == 0
    assert sink.calls == [] and review.items == []
    assert sup.completed == ["evt:c0"]


def test_analyze_error_is_counted_and_releases(tmp_path):
    w, broker, sup = _worker(tmp_path, faces=[], analyze_error=True)
    assert w.process_once() == 0
    assert w.errors == 1
    assert sup.completed == ["evt:c0"]


def test_duplicate_publish_status_does_not_count(tmp_path):
    sink = FakeSink(status="duplicate")
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([1, 0, 0, 0]))],
                             sink=sink, review=FakeReview())
    w.process_once()
    assert len(sink.calls) == 1
    assert w.matches == 0


def test_low_quality_face_is_discarded_without_publish(tmp_path):
    sink = FakeSink()
    cfg = _cfg(identity_min_sharpness=1000.0)
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([0, 1, 0, 0]))],
                             sink=sink, cfg=cfg)
    w.process_once()
    assert sink.calls == []
    assert w.discarded == 1


def _worker_two_stage(tmp_path, cands, low_fn, high_fn, sink=None):
    broker = FakeBroker(cands)
    sup = FakeSupervisor()
    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None,
        store=FakeStore(), cfg=_cfg(), sink=sink or FakeSink(),
        review_store=FakeReview(), generation="g1", local_id=1,
        review_root=str(tmp_path),
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
        analyze_low_fn=low_fn, analyze_high_fn=high_fn,
        escalate_every_negatives=4,
    )
    return w, broker, sup


def test_low_negative_escalates_only_every_n(tmp_path):
    cands = [_cand(f"evt:c{i}", i) for i in range(4)]
    high_face = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100))
    w, broker, sup = _worker_two_stage(
        tmp_path, cands, low_fn=lambda img: [], high_fn=lambda img: [high_face])
    for _ in range(3):
        w.process_once()
    assert w.high_calls == 0
    w.process_once()
    assert w.high_calls == 1
    assert w.faces == 1


def test_large_face_does_not_escalate(tmp_path):
    face = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100), det_score=0.95)
    w, _b, _s = _worker_two_stage(
        tmp_path, [_cand()], low_fn=lambda img: [face],
        high_fn=lambda img: (_ for _ in ()).throw(AssertionError("no debe escalar")))
    w.process_once()
    assert w.high_calls == 0
    assert w.faces == 1


def test_small_face_escalates_to_high(tmp_path):
    small = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 20, 20), det_score=0.9)
    big = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100), det_score=0.95)
    w, _b, _s = _worker_two_stage(
        tmp_path, [_cand()], low_fn=lambda img: [small], high_fn=lambda img: [big])
    w.process_once()
    assert w.high_calls == 1
    assert w.faces == 1


def test_low_score_escalates(tmp_path):
    weak = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100), det_score=0.3)
    w, _b, _s = _worker_two_stage(
        tmp_path, [_cand()], low_fn=lambda img: [weak], high_fn=lambda img: [])
    w.process_once()
    assert w.high_calls == 1
    assert w.faces == 1


def test_face_found_callback_fires_once_per_candidate(tmp_path):
    calls = []
    face = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100))
    broker = FakeBroker([_cand()])
    w = InferenceWorker(
        broker=broker, supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=FakeStore(), cfg=_cfg(),
        sink=FakeSink(), generation="g1", local_id=1,
        review_root=str(tmp_path),
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
        analyze_low_fn=lambda img: [face], analyze_high_fn=lambda img: [],
        on_face_found=lambda cam, evt: calls.append((cam, evt)),
    )
    w.process_once()
    assert calls == [("17", "evt")]


def test_face_found_callback_not_called_without_faces(tmp_path):
    calls = []
    w, _b, _s = _worker_two_stage(
        tmp_path, [_cand()], low_fn=lambda img: [], high_fn=lambda img: [])
    w.on_face_found = lambda cam, evt: calls.append((cam, evt))
    w.process_once()
    assert calls == []


def test_stats_include_identity_counters(tmp_path):
    w, _b, _s = _worker(tmp_path, faces=[])
    st = w.stats()
    for k in ("matches", "provisional", "reinforced", "deferred",
              "discarded", "errors", "identity"):
        assert k in st
    assert "reviews" not in st


# -- identidad: tracks, calidad y foto de busto ------------------------------

def test_small_face_never_matches_despite_high_gallery_score(tmp_path):
    """Con RF_IDENTITY_SMALL_FACE_MATCH=0 (comportamiento histórico) una cara
    < identity_match_min_side no hace match aunque el score sea 1."""
    sink = FakeSink()
    store = FakeStore({"P1": [_unit([1, 0, 0, 0])]})
    cfg = _cfg(identity_match_min_side=150.0, identity_small_face_match=False)
    face = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100))
    w = InferenceWorker(
        broker=FakeBroker([_cand()]), supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=cfg, sink=sink,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
    )
    w.process_once()
    assert w.matches == 0
    assert sink.calls == []            # low_quality bloquea match; queda en sesión
    assert w.deferred == 1


def test_two_people_same_camera_distinct_tracks_open_sessions(tmp_path):
    """Sin solape de bbox -> pistas (y sesiones) distintas aunque el embedding sea igual."""
    emb = _unit([0, 1, 0, 0])
    faces = [FakeFace(emb, bbox=(0, 0, 100, 100)),
             FakeFace(emb, bbox=(500, 500, 600, 600))]
    broker = FakeBroker([_cand("evt:c0", 0), _cand("evt:c1", 1)])
    w = InferenceWorker(
        broker=broker, supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=FakeStore({"P1": [_unit([1, 0, 0, 0])]}),
        cfg=_cfg(), sink=FakeSink(), generation="g1", local_id=1,
        review_root=str(tmp_path),
        analyze_fn=lambda img: [faces.pop(0)],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
    )
    w.process_once()
    w.process_once()
    assert w.stats()["identity"]["sessions_active"] == 2
    assert w.provisional == 0


def test_provisional_reinforce_then_match(tmp_path):
    """Provisional -> reinforce -> match sobre la misma identidad.

    Con el scoring blend (2026-12-04) una observación de una pista ya asignada
    suele superar el umbral seguro y se publica como `match`; el `reinforce`
    aparece cuando la persona aún no tiene encodings en galería (p. ej. la
    admisión rechazó la cara por tamaño/nitidez), que es justo lo que este
    test reproduce.
    """
    sink = FakeSink()
    emb = _unit([0, 1, 0, 0])
    faces = [FakeFace(emb, bbox=(0, 0, 200, 200), det_score=0.90) for _ in range(3)]
    faces.append(FakeFace(emb, bbox=(0, 0, 200, 200), det_score=0.99))
    broker = FakeBroker([_cand(f"evt:c{i}", i) for i in range(4)])
    w = InferenceWorker(
        broker=broker, supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=FakeStore({}),
        cfg=_cfg(identity_match_min_side=150.0), sink=sink,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [faces.pop(0)],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
    )
    for _ in range(4):
        w.process_once()
    verdicts = [c["verdict"] for c in sink.calls]
    assert verdicts[0] == "provisional"
    assert set(verdicts[1:]) <= {"reinforce", "match"}
    assert len({c["person"] for c in sink.calls}) == 1


def test_small_face_secure_match_publishes_without_new_identity(tmp_path):
    """Decisión 2026-12-04: una cara pequeña con match CONTUNDENTE se asigna a
    la persona existente (el embedding no entra en galería por tamaño)."""
    sink = FakeSink()
    store = FakeStore({"P1": [_unit([1, 0, 0, 0])]})
    face = FakeFace(_unit([1, 0, 0, 0]), bbox=(0, 0, 100, 100))
    w = InferenceWorker(
        broker=FakeBroker([_cand()]), supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=_cfg(identity_match_min_side=150.0),
        sink=sink, generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: "img", crop_fn=lambda i, f: b"c", encode_fn=lambda i: b"c",
    )
    w.process_once()
    assert w.matches == 1
    assert sink.calls and sink.calls[0]["person"] == "P1"
    assert sink.calls[0]["verdict"] == "match"
    assert w.provisional == 0


# -- contrato del álbum -----------------------------------------------------

def test_album_filename_is_parseable(tmp_path):
    name = album_filename("17", 1796221484.0, "abc123")
    parts = name[:-len(".jpg")].split("_")
    assert len(parts) == 5
    assert parts[0] == "17"
    assert len(parts[1]) == 10 and parts[1][4] == "-" and parts[1][7] == "-"
    # H:M:S con dos puntos: `strtotime("... HH")` devuelve false y las
    # estancias acabarían fechadas en 1970.
    assert parts[2].count(":") == 2
    assert parts[3].isdigit()
    assert parts[4] == "abc123"


def test_album_filename_roundtrips_to_real_date():
    import time

    ts = 1796221484.0
    name = album_filename("17", ts, "abc123")
    parts = name[:-len(".jpg")].split("_")
    lt = time.localtime(ts)
    assert parts[1] == time.strftime("%Y-%m-%d", lt)
    assert parts[2] == time.strftime("%H:%M:%S", lt)
    assert int(time.mktime(time.strptime(
        f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M:%S"))) == int(ts)


def test_file_publisher_writes_album(tmp_path):
    pub = file_publisher(str(tmp_path))
    pub({"person": "P1", "camera_id": "17", "local_id": 1, "event_id": "evt",
         "ts": 1796221484.0, "foto_id": "fid1", "crop": b"jpgdata"})
    d = tmp_path / "motor" / "caras" / "1" / "17" / "P1"
    files = list(d.glob("*.jpg"))
    assert len(files) == 1 and files[0].read_bytes() == b"jpgdata"
    assert files[0].name.split("_")[0] == "17"
    assert "fid1" in files[0].name


def test_file_publisher_escribe_frame_nativo_en_staging(tmp_path):
    """El frame nativo va a motor/photo_evidence/<local>/<cam>/<foto_id>.jpg (ADR-0003)."""
    pub = file_publisher(str(tmp_path))
    pub({"person": "P1", "camera_id": "17", "local_id": 1, "event_id": "evt",
         "ts": 1796221484.0, "foto_id": "fid2", "crop": b"crop", "frame": b"frame-nativo"})
    ev = tmp_path / "motor" / "photo_evidence" / "1" / "17" / "fid2.jpg"
    assert ev.read_bytes() == b"frame-nativo"
    assert not list((tmp_path / "motor" / "photo_evidence").rglob(".*.tmp"))


def test_file_publisher_sin_frame_no_crea_evidencia(tmp_path):
    pub = file_publisher(str(tmp_path))
    pub({"person": "P1", "camera_id": "17", "local_id": 1, "event_id": "evt",
         "ts": 1796221484.0, "foto_id": "fid3", "crop": b"crop", "frame": b""})
    assert not (tmp_path / "motor" / "photo_evidence").exists()


def test_evidence_jpeg_acota_lado_y_respeta_desactivado():
    import numpy as np
    from motor.core.config import Config
    from motor.stream_inference_worker import evidence_jpeg

    img = np.zeros((1080, 1920, 3), dtype=np.uint8)
    cfg = Config()
    cfg.save_original_frame = True
    cfg.evidence_max_side = 1280
    cfg.evidence_jpeg_quality = 80
    data = evidence_jpeg(img, cfg)
    import cv2
    out = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert max(out.shape[:2]) == 1280

    cfg.save_original_frame = False
    assert evidence_jpeg(img, cfg) == b""


def _late_provisional(rep):
    from motor.core.identity_service import IdentityDecision, PROVISIONAL
    return IdentityDecision(
        action=PROVISIONAL, reason="late_new_tentative", person="NUEVA1",
        session_key="1:17:0", observations=2, score=0.30, second=0.28,
        second_person="P1", representative=rep)


def test_drain_pending_pasa_nacimiento_tardio_por_la_escalera(tmp_path):
    """Un nacimiento tardío debe reevaluarse con la escalera (spec 34/36).

    Antes creaba la identidad tentativa sin comprobación: origen del patrón
    `late_new_tentative` con fichas duplicadas de la misma persona.
    """
    from motor.core.identity_service import Observation
    sink = FakeSink()
    w, _broker, _sup = _worker(tmp_path, faces=[],
                               sink=sink, cfg=_cfg(stream_cascade_birth="shadow"))
    calls = []

    class _Cascade:
        def birth_check(self, **kw):
            calls.append(kw)
            return {"person": None, "score": 0.0, "ambiguous": False,
                    "assigned_by": None, "detail": None, "candidates": []}

    w.cascade = _Cascade()
    rep = Observation(embedding=_unit([1, 0, 0, 0]), sharpness=120.0,
                      det_score=0.88, face_side=52.0, pose="f", ts=123.0,
                      key="evt:c0:0", camera_id="17", crop=b"crop",
                      bbox=[10.0, 20.0, 30.0, 40.0])
    w.identity.pending.append(_late_provisional(rep))
    w._drain_pending()

    assert len(calls) == 1
    assert calls[0]["scores"]                      # el embedding se reevaluó
    # El contexto físico llega a la escalera: sin bbox la continuidad no puede
    # distinguir un corte de pista de dos cuerpos distintos.
    assert calls[0]["current"]["bbox"] == [10.0, 20.0, 30.0, 40.0]
    assert w.birth_checked == 1
    # En shadow NO cambia la decisión, pero se publica la tentativa.
    assert len(sink.calls) == 1
    assert sink.calls[0]["verdict"] == "provisional"
    # El det_score de la representante ya no se pierde como 0.0.
    assert sink.calls[0]["det_score"] == 0.88
    # Queda registrada la comprobación como tardía.
    import json
    log = tmp_path / "motor" / "stream_published" / "cascade_birth_1.jsonl"
    row = json.loads(log.read_text().strip().splitlines()[-1])
    assert row["late"] is True and row["born"] == "NUEVA1"


def test_drain_pending_publica_frame_completo_en_photo_evidence(tmp_path):
    """Una foto nacida de sesión diferida debe llevar su frame completo."""
    from motor.core.identity_service import Observation
    from motor.stream_inference_worker import file_publisher

    pub = file_publisher(str(tmp_path))

    class _PubSink:
        def __init__(self):
            self.calls = []

        def apply(self, d):
            self.calls.append(d)
            pub(d)
            return "applied"

    sink = _PubSink()
    w, _broker, _sup = _worker(tmp_path, faces=[], sink=sink)
    w.cascade = None
    w._enqueue_consolidation = lambda p: None
    rep = Observation(embedding=_unit([1, 0, 0, 0]), sharpness=120.0,
                      det_score=0.88, face_side=52.0, pose="f", ts=123.0,
                      key="evt:d0:0", camera_id="17", crop=b"crop-tardio",
                      frame=b"frame-completo-tardio",
                      bbox=[10.0, 20.0, 30.0, 40.0])
    w.identity.pending.append(_late_provisional(rep))
    w._drain_pending()

    assert len(sink.calls) == 1
    call = sink.calls[0]
    assert call["frame"] == b"frame-completo-tardio"
    foto_id = call["foto_id"]
    ev = tmp_path / "motor" / "photo_evidence" / "1" / "17" / f"{foto_id}.jpg"
    assert ev.read_bytes() == b"frame-completo-tardio"
    album = (tmp_path / "motor" / "caras" / "1" / "17" / "NUEVA1")
    assert list(album.glob("*.jpg"))
    assert not list((tmp_path / "motor" / "photo_evidence").rglob(".*.tmp"))


def test_file_publisher_fallo_de_evidencia_no_rompe_album(tmp_path, monkeypatch):
    """Si falla el frame, la foto se publica igual y queda contado/logueado."""
    import motor.stream_inference_worker as wmod
    from motor.local_publication_sink import PublicationSink

    monkeypatch.setattr(wmod, "_write_evidence", lambda *a, **k: False)
    pub = file_publisher(str(tmp_path))
    sink = PublicationSink(str(tmp_path / "ledger.jsonl"), pub, "g1")
    status = sink.apply({
        "key": "evt:1", "generation": "g1", "person": "P1",
        "camera_id": "17", "local_id": 1, "ts": 1796221484.0,
        "foto_id": "fidfail", "crop": b"crop", "frame": b"frame"})
    assert status == PublicationSink.STATUS_APPLIED
    album = tmp_path / "motor" / "caras" / "1" / "17" / "P1"
    assert list(album.glob("*.jpg"))
    assert pub.evidence_stats()["failed"] == 1
    assert sink.stats()["evidence"]["failed"] == 1
