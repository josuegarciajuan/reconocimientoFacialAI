"""F2 — puerta de nacimiento: checks, pending y tentativa, sin bypass."""
from __future__ import annotations

import numpy as np

from motor.core.birth_gate import ALLOW, DENY, PENDING, TENTATIVE, birth_gate
from motor.core.config import Config
from motor.core.identity_service import Observation


def _cfg(**kw):
    cfg = Config()
    cfg.birth_gate = True
    cfg.identity_pose_gate = True
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(yaw=0.0, pitch=0.0, side=90.0, sharp=120.0, pose=None):
    return Observation(embedding=np.ones(8, dtype=np.float32), sharpness=sharp,
                       det_score=0.9, face_side=side, yaw=yaw, pitch=pitch,
                       pose=pose, ts=1.0)


def test_frontal_nace():
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == ALLOW


def test_sin_frontal_una_observacion_queda_pending():
    o = _obs(yaw=70.0, pose="pi")
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == PENDING


def test_sin_frontal_multi_pose_y_tiempo_nace():
    obs = [_obs(yaw=50.0, pose="m45d"), _obs(yaw=70.0, pose="pi"),
           _obs(yaw=45.0, pose="m45i")]
    r = birth_gate(observations=obs, rep=obs[0], cfg=_cfg(), age_s=4.0)
    assert r.decision == ALLOW


def test_tope_diferido_crea_tentativa():
    o = _obs(yaw=70.0, pose="pi")
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=901.0)
    assert r.decision == TENTATIVE


def test_calidad_deniega():
    o = _obs(side=10.0)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=5.0)
    assert r.decision == DENY


def test_torso_no_basta_solo():
    o = _obs(yaw=70.0, pose="pi")
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5,
                   torso_fresh=True)
    assert r.decision == PENDING


def test_silueta_no_veta_nacimiento():
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5,
                   sil_score=0.01)
    assert r.decision == ALLOW


def test_profile_only_usa_evidencia_sostenida():
    obs = [_obs(yaw=65.0, pose="pi"), _obs(yaw=70.0, pose="pi"),
           _obs(yaw=60.0, pose="pd")]
    r = birth_gate(observations=obs, rep=obs[0], cfg=_cfg(), age_s=4.0,
                   path="profile_only", profile_only=True)
    assert r.decision == ALLOW


def test_contradiccion_cara_buena_no_fusiona():
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=5.0,
                   candidate_good_face_incompatible=True)
    assert r.decision == DENY


def test_gate_off_permite():
    o = _obs(side=10.0)
    r = birth_gate(observations=[o], rep=o,
                   cfg=_cfg(birth_gate=False), age_s=0.0)
    # Calidad primero: una cara inválida no nace ni con la puerta apagada.
    assert r.decision == DENY
    o2 = _obs()
    r2 = birth_gate(observations=[o2], rep=o2,
                    cfg=_cfg(birth_gate=False), age_s=0.0)
    assert r2.decision == ALLOW
