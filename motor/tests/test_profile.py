"""Tests del perfilado por etapa del worker — spec 34, A3.

Con `RF_PROFILE=1` (`profile_enabled`) el worker acumula tiempos por etapa y
los expone en `stats()["profile_ms"]`. Sin el flag no mide NADA (dict vacío).
"""
from __future__ import annotations

import time

from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.model import Face
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker

STAGES = ("decode", "detect_low", "detect_escalado", "embed",
          "decide", "admit", "encode", "publish")


class FakeStore:
    def __init__(self, persons=None):
        self._p = dict(persons or {})

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, *a, **k):
        pass


class FakeBroker:
    def __init__(self, items):
        self.items = list(items)

    def pop(self):
        return self.items.pop(0) if self.items else None

    def pending(self):
        return len(self.items)


class FakeSupervisor:
    def complete_with(self, release, candidate):
        release(candidate)


class FakeSink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def _face(bbox, score, emb) -> Face:
    return Face(bbox=tuple(int(v) for v in bbox), det_score=float(score),
                embedding=np.asarray(emb, dtype=np.float32),
                pose=(0.0, 0.0, 0.0))


def _cfg(profile: bool) -> Config:
    cfg = Config()
    cfg.facezone_enabled = False
    cfg.identity_min_sharpness = 0.0     # imagen sintética (sin textura)
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.profile_enabled = profile
    return cfg


def _worker(tmp_path, *, profile: bool):
    store = FakeStore({"P1": [_unit([1, 0, 0, 0])]})
    sink = FakeSink()
    cand = FrameCandidate(candidate_id="evt:c0", event_id="evt", local_id=1,
                          camera_id="17", frame_idx=0, frame_ts=time.time(),
                          bucket_idx=0)
    img = np.zeros((600, 800, 3), dtype=np.uint8)
    full_shape = img.shape[:2]
    emb_p1 = _unit([1, 0, 0, 0])

    def low(image):
        if image.shape[:2] == full_shape:
            # lado grande pero score bajo -> dispara el escalado
            return [_face((300, 200, 500, 400), 0.5, emb_p1)]
        # cara del recorte: centrada (el recorte es simétrico) y score alto
        h, w = image.shape[:2]
        half = max(4, int(round(min(h, w) * 0.30 / 2.0)))
        return [_face((w // 2 - half, h // 2 - half,
                       w // 2 + half, h // 2 + half), 0.95, emb_p1)]

    w = InferenceWorker(
        broker=FakeBroker([cand]), supervisor=FakeSupervisor(),
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None, store=store, cfg=_cfg(profile), sink=sink,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_low_fn=low,
        analyze_high_fn=lambda _i: (_ for _ in ()).throw(
            AssertionError("no debe usar high")),
        decode_fn=lambda _j: img, crop_fn=lambda i, f: b"c",
        encode_fn=lambda i: b"c",
    )
    return w, sink


def test_profile_acumula_tiempos_por_etapa(tmp_path):
    w, sink = _worker(tmp_path, profile=True)
    assert w.process_once() == 1
    assert sink.calls, "la candidata debe publicarse (match con P1)"

    prof = w.stats()["profile_ms"]
    assert prof, "con el flag debe haber medidas"
    for stage in STAGES:
        assert stage in prof, f"falta la etapa {stage}: {sorted(prof)}"
        assert prof[stage]["n"] >= 1
        assert prof[stage]["mean_ms"] > 0.0


def test_sin_flag_profile_va_vacio(tmp_path):
    w, _sink = _worker(tmp_path, profile=False)
    w.process_once()
    assert w.stats()["profile_ms"] == {}
