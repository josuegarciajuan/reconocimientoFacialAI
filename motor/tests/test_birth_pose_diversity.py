"""F2 — nacimiento con plantillas multi-pose (no 3 fotogramas idénticos)."""
from __future__ import annotations

import numpy as np

from motor.core.identity_service import Observation, _Session


def _obs(vec, pose, sharp=50.0):
    return Observation(embedding=np.asarray(vec, dtype=np.float32),
                       sharpness=sharp, det_score=0.9, face_side=90.0,
                       pose=pose, ts=0.0)


def test_elige_una_frontal_y_diversidad():
    s = _Session(key="k", local_id=1, camera_id="1", created=0.0, last=0.0)
    s.observations = [
        _obs([1, 0, 0], "m45d", 99.0),
        _obs([0.99, 0.01, 0], "m45i", 98.0),
        _obs([0, 1, 0], "f", 40.0),
        _obs([0, 0, 1], "pi", 30.0),
    ]
    cands = s.best_candidates(3)
    poses = [c.pose for c in cands]
    assert "f" in poses
    assert len(set(poses)) >= 2


def test_sin_frontal_fuerza_dos_poses():
    s = _Session(key="k", local_id=1, camera_id="1", created=0.0, last=0.0)
    s.observations = [
        _obs([1, 0, 0], "m45d"),
        _obs([0.99, 0.01, 0], "m45d"),
        _obs([0, 1, 0], "pi"),
    ]
    cands = s.best_candidates(3)
    assert len(set(c.pose for c in cands)) >= 2
