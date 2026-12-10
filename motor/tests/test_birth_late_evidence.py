"""F1 — la publicación tardía pasa torso y silueta REALES a la escalera."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import PROVISIONAL, IdentityDecision
from motor.stream_inference_worker import InferenceWorker


class _Cascade:
    def __init__(self):
        self.kwargs = None

    def birth_check(self, **kw):
        self.kwargs = kw
        return {"person": None, "score": 0.0, "ambiguous": False,
                "assigned_by": None, "detail": None,
                "candidates": []}


class _Identity:
    @contextlib.contextmanager
    def usar_camara(self, cam):
        yield

    def _score(self, obs):
        return SimpleNamespace(scores={"A": 0.30})

    def revert_provisional(self, key, person):
        pass

    def confirm_profile_session(self, key, person):
        pass


def _worker(tmp_path):
    w = InferenceWorker.__new__(InferenceWorker)
    w.cfg = Config()
    w.cfg.stream_cascade_birth = "shadow"
    w.identity = _Identity()
    w.cascade = _Cascade()
    w.review_root = str(tmp_path)
    w.local_id = 1
    w.clock = lambda: 1000.0
    w.birth_checked = w.birth_would_assign = 0
    w.birth_ambiguous = w.birth_assigned = 0
    return w


def test_publicacion_tardia_transporta_torso_y_silueta(tmp_path):
    w = _worker(tmp_path)
    torso = np.ones(144, dtype=np.float32)
    sil = np.ones(12, dtype=np.float32)
    rep = SimpleNamespace(
        pose="m45d", sharpness=80.0, torso=torso, sil=sil, ts=1000.0,
        camera_id="19", bbox=[0, 0, 10, 10], face_side=60.0, key="evt:0:0",
        embedding=np.ones(4, dtype=np.float32), det_score=0.9,
        frame_w=1920.0, frame_h=1080.0, crop=None)
    d = IdentityDecision(PROVISIONAL, "late_new_tentative", person="X",
                         session_key="s", observations=2)
    w._birth_cascade_late(d, rep)
    assert w.cascade.kwargs["torso_desc"] is torso
    assert w.cascade.kwargs["silueta"] is sil
