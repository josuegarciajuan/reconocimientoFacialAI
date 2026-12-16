"""Calidad combinada p_fiable (spec 50, Fase 3)."""
from __future__ import annotations

from types import SimpleNamespace

from motor.core.calidad_fiable import (
    MODELO_DEFECTO, debe_aceptar, p_fiable)
from motor.core.config import Config


def _obs(**kw):
    base = dict(face_side=20.0, sharpness_norm=90.0, det_score=0.8,
                emb_norm=22.0, sharpness=100.0)
    base.update(kw)
    return SimpleNamespace(**base)


def test_cara_pequena_pero_nitida_y_frontal_se_acepta():
    cfg = Config()
    cfg.calidad_fiable_enabled = True
    cfg.calidad_fiable_min = 0.85
    obs = _obs()
    assert p_fiable(obs) >= 0.85
    assert debe_aceptar(obs, "small_face", cfg) is True


def test_cara_borrosa_no_se_acepta():
    cfg = Config()
    obs = _obs(sharpness_norm=18.0, face_side=18.0, emb_norm=13.0,
               det_score=0.56)
    assert debe_aceptar(obs, "low_sharpness", cfg) is False


def test_motivos_no_de_calidad_no_aplican():
    cfg = Config()
    obs = _obs()
    assert debe_aceptar(obs, "profile_cascade", cfg) is False
    assert debe_aceptar(obs, "no_evidence", cfg) is False


def test_piso_absoluto_de_lado_no_se_rescata():
    cfg = Config()
    cfg.identity_hard_floor_side = 16.0
    assert debe_aceptar(_obs(face_side=12.0), "small_face", cfg) is False


def test_flag_apagado_no_acepta():
    cfg = Config()
    cfg.calidad_fiable_enabled = False
    assert debe_aceptar(_obs(), "small_face", cfg) is False


def test_modelo_corrupto_usa_defecto():
    from motor.core.calidad_fiable import cargar_modelo

    m = cargar_modelo("/ruta/que/no/existe.json")
    assert m is MODELO_DEFECTO
