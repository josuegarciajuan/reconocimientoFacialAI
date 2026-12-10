"""F3 — calibración por pose: entrena, guarda/carga y predice."""
from __future__ import annotations

import numpy as np

from motor.core.calibration_pose import (PoseCalibrator, feature_vector,
                                         split_group_aware)


def _rows(n=80, seed=0):
    rng = np.random.RandomState(seed)
    X, y = [], []
    for _ in range(n):
        score = float(rng.uniform(0.1, 0.8))
        yaw = float(rng.uniform(0, 80))
        # Regla sintética: score alto y pose frontal => positivo.
        label = 1 if (score > 0.45 and yaw < 45) else 0
        X.append(feature_vector(score, yaw=yaw, pitch=10, side=90,
                                sharpness=80, n_templates=3,
                                camera=str(rng.randint(1, 5))))
        y.append(label)
    return np.asarray(X), np.asarray(y)


def test_entrena_y_separa():
    X, y = _rows()
    model = PoseCalibrator().fit(X, y, epochs=400, lr=0.3)
    pos = model.predict_proba(feature_vector(0.70, yaw=10, side=90,
                                             sharpness=90, n_templates=4))
    neg = model.predict_proba(feature_vector(0.20, yaw=80, side=90,
                                             sharpness=90, n_templates=1))
    assert pos > neg


def test_guarda_y_carga(tmp_path):
    X, y = _rows()
    model = PoseCalibrator().fit(X, y, epochs=50)
    p = tmp_path / "cal.json"
    model.save(str(p))
    loaded = PoseCalibrator.load(str(p))
    assert loaded is not None
    x = feature_vector(0.5, yaw=20)
    assert abs(model.predict_proba(x) - loaded.predict_proba(x)) < 1e-9


def test_grupos_aware():
    rows = [{"camera": "1"}, {"camera": "2"}, {"camera": "1"}]
    groups = split_group_aware(rows, "camera")
    assert sorted(len(g) for g in groups) == [1, 2]


def test_servicio_carga_modelo_y_devuelve_probabilidad(tmp_path):
    """`RF_POSE_CALIB=active` + modelo => probabilidad calculada (no None)."""
    from types import SimpleNamespace
    from motor.core.config import Config
    from motor.core.identity_service import AutonomousIdentityService, Observation
    import numpy as np
    from motor.core.store import FaceStore

    X, y = _rows()
    model = PoseCalibrator().fit(X, y, epochs=200, lr=0.3)
    mp = tmp_path / "pose.json"
    model.save(str(mp))
    store = FaceStore(str(tmp_path / "motor/bbdd_reconocimiento/1/face_enc_v2"))
    cfg = Config()
    cfg.pose_calib = "active"
    cfg.pose_calib_model = str(mp)
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 0.0)
    obs = Observation(embedding=np.ones(4, dtype=np.float32), sharpness=90.0,
                      det_score=0.9, face_side=90.0, yaw=10.0, pose="f")
    res = SimpleNamespace(best_score=0.55, verdict="match")
    proba = svc._shadow_pose_calib(obs, res, "19")
    assert proba is not None and 0.0 <= proba <= 1.0
