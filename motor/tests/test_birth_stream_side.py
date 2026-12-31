"""V4.12 — una cara pequeña REAL en el substream no crea ficha."""
import numpy as np

from motor.core.birth_gate import ALLOW, DENY, birth_gate
from motor.core.config import Config
from motor.core.identity_service import Observation


def _obs(side=90.0, stream=0.0):
    return Observation(embedding=np.ones(8, dtype=np.float32),
                       sharpness=120.0, det_score=0.9, face_side=side,
                       face_side_stream=stream, yaw=0.0, pitch=0.0, ts=1.0)


def _cfg(**kw):
    cfg = Config()
    cfg.birth_gate = True
    cfg.identity_birth_min_stream_side = 24.0
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_cara_pequena_stream_denegada():
    # 20 px reales (substream) escalados a 54 px del principal.
    o = _obs(side=54.0, stream=20.0)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == DENY
    assert r.reason == "cara_pequena_stream"
    assert r.checks["lado_stream"] == 20.0


def test_cara_grande_stream_permitida():
    o = _obs(side=90.0, stream=30.0)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == ALLOW


def test_flag_apagada_no_cambia_nada():
    o = _obs(side=54.0, stream=20.0)
    r = birth_gate(observations=[o], rep=o,
                   cfg=_cfg(identity_birth_min_stream_side=0.0), age_s=0.5)
    assert r.decision == ALLOW


def test_hq_puede_crear_con_cara_pequena_stream():
    from dataclasses import replace
    o = _obs(side=54.0, stream=20.0)
    o_hq = replace(o, from_hq=True)
    r = birth_gate(observations=[o_hq], rep=o_hq, cfg=_cfg(), age_s=0.5)
    assert r.decision == ALLOW
