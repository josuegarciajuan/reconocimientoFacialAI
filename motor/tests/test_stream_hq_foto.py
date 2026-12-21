"""El stream encola fotos HQ (multi-frame) en el contrato del worker único."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.stream_inference_worker import InferenceWorker


def _worker(tmp_path):
    w = InferenceWorker.__new__(InferenceWorker)
    w._base_cfg = Config()
    w._hq_frames = {}
    w._hq_media_pending = {}
    w.review_root = str(tmp_path)
    w.hq_queued = 0
    return w


def test_stream_encola_job_hq_al_vencer_con_un_frame(tmp_path):
    w = _worker(tmp_path)
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    face = SimpleNamespace(det_score=0.9)
    w._remember_hq_frame("1:40:7", img, face, (80, 60, 120, 120))
    assert "1:40:7" in w._hq_frames
    w._queue_stream_hq(
        {"session_key": "1:40:7", "local_id": 1, "camera_id": "40",
         "ts": 1000.0}, "PERSONA", "abc123")
    assert w._hq_media_pending
    # Con un solo frame espera el plazo; el flush forzado lo encola.
    w._flush_stream_hq()
    assert w.hq_queued == 0
    w._flush_stream_hq(force=True)
    qdir = tmp_path / "motor" / "photo_queue" / "1" / "40"
    jobs = list(qdir.glob("*.json"))
    assert len(jobs) == 1
    job = json.loads(jobs[0].read_text())
    assert job["out"].endswith(".jpg")
    assert len(job["frames"]) == 1
    assert os.path.exists(job["frames"][0]["src"])
    assert w.hq_queued == 1
    # Si no hay frames de la pista no se encola nada y no rompe.
    w._queue_stream_hq({"session_key": "x", "local_id": 1, "camera_id": "40"},
                       "PERSONA", "def456")
    w._flush_stream_hq(force=True)


def test_stream_acumula_varios_frames_para_mf_sr(tmp_path):
    w = _worker(tmp_path)
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    face = SimpleNamespace(det_score=0.9)
    w._remember_hq_frame("1:40:8", img, face, (80, 60, 120, 120))
    w._queue_stream_hq(
        {"session_key": "1:40:8", "local_id": 1, "camera_id": "40",
         "ts": 1000.0}, "PERSONA", "abc999")
    w._remember_hq_frame("1:40:8", img, face, (82, 60, 122, 120))
    w._flush_stream_hq()
    qdir = tmp_path / "motor" / "photo_queue" / "1" / "40"
    job = json.loads(next(qdir.glob("*.json")).read_text())
    assert len(job["frames"]) == 2
