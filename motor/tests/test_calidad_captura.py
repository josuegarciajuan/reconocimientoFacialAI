"""Spec 50: prefiltro en detección, redetección corporal y calidad de candidato."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_camera_worker import CameraWorker
from motor.stream_inference_worker import InferenceWorker


def _candidate(**kw):
    base = dict(
        candidate_id="e:c0", event_id="e", local_id=1, camera_id="40",
        frame_idx=0, frame_ts=1.0, bucket_idx=0)
    base.update(kw)
    return FrameCandidate(**base)


def test_encodificador_de_candidato_separa_calidad():
    class _Frame:
        shape = (10, 10, 3)

    calls = []
    worker = CameraWorker.__new__(CameraWorker)
    worker.encoder = lambda f: calls.append("base") or b"base"
    worker.candidate_encoder = lambda f: calls.append("cand") or b"cand"
    worker.buffer = SimpleNamespace(
        push=lambda *a, **k: None, pin=lambda *a, **k: True)
    worker.selector = SimpleNamespace(offer=lambda *a, **k: _candidate())
    worker.motion = SimpleNamespace(
        process=lambda f: (0, False), last_bbox_norm=None)
    worker.resize = lambda f: f
    worker.quality_fn = lambda f: 0.0
    worker.crossing_tracker = None
    worker.buffer_fps = 0.0
    worker._last_enc_ts = 0.0
    worker._event_started_ts = 0.0
    worker.max_event_s = 180.0
    worker.early_motion_trigger = True
    worker.event_open = True
    worker.event_id = "e"
    worker._keep_evidence = False
    worker._reasons = set()
    worker._event_candidates = []
    worker._proc_samples = __import__("collections").deque()
    worker.frame_idx = 0
    worker.frames = 0
    worker.last_frame_ts = 0.0
    worker.last_motion_ts = 0.0
    worker.events = 0
    worker.clock = lambda: 1.0
    worker.on_candidate = lambda c: None
    worker.on_event_closed = lambda e: None
    worker.event_end_grace_s = 1.5
    worker.crossings = 0
    worker.on_crossing = None
    emitted = worker.process_frame(_Frame(), ts=1.0)
    assert emitted, "el candidato debe emitirse"
    assert "cand" in calls


def _worker_con(cfg):
    w = InferenceWorker.__new__(InferenceWorker)
    w._base_cfg = cfg
    w._tls = __import__("threading").local()
    w._cfg_for = lambda cam: cfg
    return w


def test_redetect_body_devuelve_caras_mapeadas_al_frame():
    cfg = Config()
    cfg.body_redetect_enabled = True
    cfg.body_redetect_upscale = 2.0
    w = _worker_con(cfg)

    class _Face:
        def __init__(self):
            self.bbox = (60, 60, 100, 100)
            self.kps = None
            self.landmarks = None
            self.embedding = [1.0, 0.0]
            self.det_score = 0.8

    llamadas = []

    def _analyze_low(crop):
        llamadas.append(crop.shape[:2])
        return [_Face()]

    w.analyze_low = _analyze_low
    img = np.zeros((400, 400, 3), dtype=np.uint8)
    cand = _candidate(body_tracks=({"track_key": "t", "bbox": [0.25, 0.25, 0.5, 0.5]},))
    out = w._redetect_body(img, cand)
    assert len(out) == 1
    # 100 px de caja * 2 = 200 px de recorte ampliado
    assert llamadas == [(200, 200)]
    assert out[0].bbox[0] < 200 and out[0].det_score == 0.8


def test_redetect_body_desactivado_no_detecta():
    cfg = Config()
    cfg.body_redetect_enabled = False
    w = _worker_con(cfg)
    w.analyze_low = lambda crop: (_ for _ in ()).throw(AssertionError("no debe llamarse"))
    img = np.zeros((400, 400, 3), dtype=np.uint8)
    cand = _candidate(body_tracks=({"track_key": "t", "bbox": [0.25, 0.25, 0.5, 0.5]},))
    assert w._redetect_body(img, cand) == []
