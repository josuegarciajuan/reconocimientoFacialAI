"""Publicación de evidencia para pases sin identidad resuelta (sin_rostro)."""
from __future__ import annotations

import json
import os
import time

from motor.core.config import Config
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import (
    InferenceWorker,
    build_sidecar,
    file_publisher,
)


def test_build_sidecar_sin_rostro_sin_persona():
    side = build_sidecar({
        "person": None, "verdict": "discard", "reason": "small_face",
        "sin_rostro": True, "generation": "g1", "session_key": "1:17:7",
        "camera_id": "17", "local_id": 1, "ts": 1000.0,
    })
    assert side["estado"] == "sin_rostro"
    assert side["person"] is None
    assert side["clave"] == "g1:1:17:7"


def test_build_sidecar_presencia_sin_cara_no_cuenta_como_cara():
    """Una presencia de cuerpo (`sin_cara`) NO es una cara detectada: n_caras=0.

    Antes el sidecar escribía `n_caras: 1` fijo y el panel la listaba en
    "Caras sin identificar" (88 % de la sección en producción).
    """
    side = build_sidecar({
        "person": None, "verdict": "discard", "reason": "sin_cara",
        "sin_rostro": True, "generation": "g1", "session_key": "evt:1-1",
        "camera_id": "17", "local_id": 1, "ts": 1000.0, "face_side": 0.0,
    })
    assert side["estado"] == "sin_rostro"
    assert side["n_caras"] == 0


def test_build_sidecar_cara_descartada_cuenta_como_cara():
    """Una cara real descartada/diferida sí es una cara (n_caras=1)."""
    side = build_sidecar({
        "person": None, "verdict": "discard", "reason": "low_faceness",
        "sin_rostro": True, "generation": "g1", "session_key": "1:19:19",
        "camera_id": "19", "local_id": 1, "ts": 1000.0, "face_side": 99.0,
    })
    assert side["estado"] == "sin_rostro"
    assert side["n_caras"] == 1


def test_build_sidecar_con_persona_sigue_asignado():
    side = build_sidecar({
        "person": "AbC123", "verdict": "match", "generation": "g1",
        "session_key": "1:17:7", "camera_id": "17", "local_id": 1,
        "ts": 1000.0,
    })
    assert side["estado"] == "asignado"
    assert side["person"] == "AbC123"


def test_file_publisher_sin_rostro_escribe_carpeta_y_sidecar(tmp_path):
    pub = file_publisher(str(tmp_path))
    pub({
        "sin_rostro": True, "person": None, "verdict": "discard",
        "reason": "small_face", "camera_id": "17", "local_id": 1,
        "ts": 1000.0, "crop": b"jpeg", "frame": b"frame",
        "generation": "g1", "session_key": "1:17:7", "foto_id": "f1",
    })
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    files = sorted(p.name for p in base.iterdir())
    jpgs = [f for f in files if f.endswith(".jpg")]
    assert len(jpgs) == 1
    side_path = base / (jpgs[0] + ".json")
    side = json.loads(side_path.read_text(encoding="utf-8"))
    assert side["estado"] == "sin_rostro"
    assert side["person"] is None
    assert (base / jpgs[0]).read_bytes() == b"jpeg"
    ev = tmp_path / "motor" / "photo_evidence" / "1" / "17" / "f1.jpg"
    assert ev.read_bytes() == b"frame"


class _Sink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"

    def is_applied(self, key):
        return any(c.get("key") == key for c in self.calls)


class _Sup:
    def complete_with(self, release, cand):
        release(cand)


class _Broker:
    def __init__(self, cand):
        self.cand = cand

    def __call__(self):
        c, self.cand = self.cand, None
        return c, 0.0

    def pop_with_meta(self):
        return self()

    def complete(self, c):
        pass


def _cfg(**kw):
    cfg = Config()
    cfg.stream_publish_sin_rostro = True
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 20.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 2
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _worker_sin_cara(tmp_path, cand, sink, *, cfg=None, analyze=None):
    class Store:
        path = str(tmp_path / "face_enc_v2")

        def persons(self):
            return []

        def person(self, cod):
            return {}

    class Buf:
        jpeg = b"jpg"

    w = InferenceWorker(
        broker=_Broker(cand), supervisor=_Sup(),
        buffer_for=lambda c: Buf(), release=lambda c: None,
        store=Store(), cfg=cfg or _cfg(), sink=sink, generation="g1",
        local_id=1, review_root=str(tmp_path),
        analyze_fn=analyze or (lambda img: []),
        decode_fn=lambda j: object(), crop_fn=lambda i, f: b"crop",
        encode_fn=lambda i: b"crop",
    )
    return w


def test_presencia_sin_cara_con_body_track_publica_una_vez(tmp_path):
    sink = _Sink()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=time.time(), bucket_idx=0,
        body_tracks=({"track_key": "t1", "bbox": [0.2, 0.2, 0.5, 0.9]},))
    w = _worker_sin_cara(tmp_path, cand, sink)
    w.process_once()
    sin = [c for c in sink.calls if c.get("sin_rostro")]
    assert len(sin) == 1
    d = sin[0]
    assert d["key"] == "sin_rostro:evt:evt"
    assert d["session_key"] == "evt:evt"
    assert d["person"] is None
    assert d["body_track_key"] == "t1"
    assert d["reason"] == "sin_cara"


def test_presencia_sin_cara_sin_evidencia_no_publica(tmp_path):
    sink = _Sink()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=time.time(), bucket_idx=0)
    w = _worker_sin_cara(tmp_path, cand, sink)
    w.process_once()
    assert sink.calls == []


def test_presencia_sin_cara_por_roi_exige_umbral(tmp_path):
    sink = _Sink()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=time.time(), bucket_idx=0,
        roi=(0.1, 0.1, 0.4, 0.5), motion_ratio=0.01)
    w = _worker_sin_cara(tmp_path, cand, sink)
    w.process_once()
    assert sink.calls == []
    cand2 = FrameCandidate(
        candidate_id="evt:c1", event_id="evt2", local_id=1, camera_id="17",
        frame_idx=1, frame_ts=time.time(), bucket_idx=0,
        roi=(0.1, 0.1, 0.4, 0.5), motion_ratio=0.2)
    sink2 = _Sink()
    w2 = _worker_sin_cara(tmp_path, cand2, sink2)
    w2.process_once()
    sin = [c for c in sink2.calls if c.get("sin_rostro")]
    assert len(sin) == 1


def test_presencia_sin_cara_no_repite_por_evento(tmp_path):
    sink = _Sink()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=time.time(), bucket_idx=0,
        body_tracks=({"track_key": "t1", "bbox": [0.2, 0.2, 0.5, 0.9]},))
    w = _worker_sin_cara(tmp_path, cand, sink)
    w.process_once()
    # Segunda pasada: _Broker ya no devuelve candidato, repetimos inyectando
    # otro candidato del mismo evento con is_applied del sink.
    cand2 = FrameCandidate(
        candidate_id="evt:c1", event_id="evt", local_id=1, camera_id="17",
        frame_idx=1, frame_ts=time.time(), bucket_idx=0,
        body_tracks=({"track_key": "t1", "bbox": [0.2, 0.2, 0.5, 0.9]},))
    w.broker = _Broker(cand2)
    w.process_once()
    sin = [c for c in sink.calls if c.get("sin_rostro")]
    assert len(sin) == 1


def test_descarte_publica_sin_rostro_y_no_repite_por_pista(tmp_path):
    class Face:
        embedding = [1.0, 0.0, 0.0]
        bbox = (0, 0, 10, 10)  # < min_face_side -> small_face (discard)
        det_score = 0.9

    class Store:
        path = str(tmp_path / "face_enc_v2")

        def persons(self):
            return []

        def person(self, cod):
            return {}

    sink = _Sink()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=time.time(), bucket_idx=0)

    class Buf:
        jpeg = b"jpg"

    w = InferenceWorker(
        broker=_Broker(cand), supervisor=_Sup(),
        buffer_for=lambda c: Buf(), release=lambda c: None,
        store=Store(), cfg=_cfg(), sink=sink, generation="g1",
        local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [Face()],
        decode_fn=lambda j: object(), crop_fn=lambda i, f: b"crop",
        encode_fn=lambda i: b"crop",
    )
    w.process_once()
    sin = [c for c in sink.calls if c.get("sin_rostro")]
    assert len(sin) == 1
    d = sin[0]
    assert d["person"] is None
    assert d["verdict"] == "discard"
    assert d["key"].startswith("sin_rostro:")
    assert d["session_key"]
