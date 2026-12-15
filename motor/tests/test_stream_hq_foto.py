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
    w.review_root = str(tmp_path)
    w.hq_queued = 0
    return w


def test_stream_encola_job_hq_con_frames_de_busto(tmp_path):
    w = _worker(tmp_path)
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    face = SimpleNamespace(det_score=0.9)
    w._remember_hq_frame("1:40:7", img, face, (80, 60, 120, 120))
    assert "1:40:7" in w._hq_frames
    w._queue_stream_hq(
        {"session_key": "1:40:7", "local_id": 1, "camera_id": "40",
         "ts": 1000.0}, "PERSONA", "abc123")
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
