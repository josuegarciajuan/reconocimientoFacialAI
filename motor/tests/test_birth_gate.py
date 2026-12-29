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


def test_candidato_plausible_exige_evidencia_minima():
    """Con un candidato >= birth_candidate_floor NO basta una frontal aislada.

    Antes 641 de 835 altas de producción se hicieron con obs=1 y acabaron
    duplicadas (207 tentativas activas, 176 con 1-2 avistamientos).
    """
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5,
                   candidate_scores={"P": 0.25})
    assert r.decision == PENDING
    assert r.reason == "candidato_evidencia_insuficiente"


def test_candidato_plausible_con_evidencia_minima_nace():
    obs = [_obs(), _obs(), _obs()]
    r = birth_gate(observations=obs, rep=obs[0], cfg=_cfg(), age_s=4.0,
                   candidate_scores={"P": 0.25})
    assert r.decision == ALLOW


def test_candidato_plausible_pasado_el_tope_nace_tentativa():
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=901.0,
                   candidate_scores={"P": 0.25})
    assert r.decision == TENTATIVE


def test_sin_candidato_la_frontal_aislada_sigue_naciendo():
    """Un desconocido (candidato por debajo del suelo) no se ve afectado."""
    o = _obs()
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5,
                   candidate_scores={"P": 0.05})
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


# ---------------------------------------------------------------------------
# 2026-12-11 — calidad con UNA sola observación (fichas duplicadas 4 y 21).
# ---------------------------------------------------------------------------

def _with_grad(o, grad):
    import dataclasses
    return dataclasses.replace(o, gradient=grad)


def test_una_observacion_borrosa_queda_pending():
    o = _with_grad(_obs(), 32.3)      # ficha 4 real (medido)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == PENDING
    assert r.reason == "calidad_insuficiente_una_obs"
    assert r.checks["calidad_una_obs"] is False


def test_una_observacion_nitida_nace():
    o = _with_grad(_obs(), 51.7)      # nacimiento correcto más flojo medido
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == ALLOW


def test_dos_observaciones_borrosas_nacen():
    """La regla es SOLO para evidencia aislada: con dos pases no se difiere."""
    a = _with_grad(_obs(), 30.0)
    b = _with_grad(_obs(), 31.0)
    r = birth_gate(observations=[a, b], rep=a, cfg=_cfg(), age_s=2.0)
    assert r.decision == ALLOW


def test_sin_gradiente_no_cambia_nada():
    """Compatibilidad: llamadores que no miden gradiente no se ven afectados."""
    o = _obs()
    assert getattr(o, "gradient", None) is None
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.decision == ALLOW


def test_flag_cero_desactiva_la_regla():
    o = _with_grad(_obs(), 10.0)
    r = birth_gate(observations=[o], rep=o,
                   cfg=_cfg(birth_min_quality_grad=0.0), age_s=0.5)
    assert r.decision == ALLOW


def test_borrosa_con_tope_difiere_a_tentativa():
    o = _with_grad(_obs(), 38.3)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=901.0)
    assert r.decision == TENTATIVE
    assert r.tentative is True


def test_perfil_aislado_no_usa_la_regla_de_gradiente():
    """El camino perfil_only ya exige evidencia sostenida: la regla no aplica."""
    obs = [_with_grad(_obs(yaw=65.0, pose="pi"), 20.0),
           _with_grad(_obs(yaw=70.0, pose="pi"), 20.0),
           _with_grad(_obs(yaw=60.0, pose="pd"), 20.0)]
    r = birth_gate(observations=obs, rep=obs[0], cfg=_cfg(), age_s=4.0,
                   path="profile_only", profile_only=True)
    assert r.decision == ALLOW


def test_auditoria_incluye_diagnostico_de_calidad():
    o = _with_grad(_obs(), 32.3)
    r = birth_gate(observations=[o], rep=o, cfg=_cfg(), age_s=0.5)
    assert r.checks["grad"] == 32.3
    assert "nitidez" in r.checks and "lado" in r.checks
