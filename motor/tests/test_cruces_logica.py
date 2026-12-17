"""Tests de la fase lógica de cruces (punto pies, trayectoria, muerte, semilla
de lado y cooldown direccional).

Cada flag tiene su default histórico apagado; aquí se comprueba el antes/después
sobre el banco sintético y los casos unitarios de borde.
"""
from __future__ import annotations

import numpy as np
import cv2

from motor.cruces import CrossingConfig, CrossingEngine, Line
from motor.eval_cruces_suite import (
    NEW_FPS,
    LINE,
    _evaluate,
    build_cases,
    run_case,
)
CASES = {c.name: c for c in build_cases()}


def _run(name: str, fps: float, mode: str = "spatial", **overrides) -> dict:
    return run_case(CASES[name], fps, mode, **overrides)


# -- 1. Punto de contacto con el suelo (point_mode=feet) --------------------

def test_linea_suelo_torso_default_center_falla_por_ser_fuera_segmento():
    for fps in NEW_FPS:
        res = _run("linea_suelo_torso", fps)
        assert res["detected"] == 0, f"{fps}: {res['events']}"
        assert res["stats"]["rejected_outside_segment"] >= 1


def test_linea_suelo_torso_con_feet_cuenta_el_cruce():
    for fps in NEW_FPS:
        res = _run("linea_suelo_torso", fps, point_mode="feet")
        ok, det, *_ = _evaluate(CASES["linea_suelo_torso"], res)
        assert ok and det == 1, f"{fps}: {res['events']}"
        # El bbox del evento se sigue guardando en coordenadas del cuerpo.
        bbox = res["events"][0].bbox
        assert bbox is not None and bbox[3] >= 120.0


def test_point_mode_es_center_por_defecto_y_no_cambia_bbox():
    cfg = CrossingConfig()
    assert cfg.point_mode == "center"
    # El mismo paso da 1 con center y con feet cuando el segmento cubre todo.
    for mode in ("center", "feet"):
        res = _run("1_persona", 8, point_mode=mode)
        assert res["detected"] == 1


# -- 2. Confirmación por trayectoria ---------------------------------------

def test_trajectory_confirm_acepta_en_la_misma_lectura_si_ambos_fuera():
    for fps in NEW_FPS:
        base = _run("sale_de_plano_tras_cruzar", fps)
        assert base["detected"] == 0
        res = _run("sale_de_plano_tras_cruzar", fps,
                   trajectory_confirm=True)
        ok, det, *_ = _evaluate(CASES["sale_de_plano_tras_cruzar"], res)
        assert ok and det == 1, f"{fps}: {res['events']}"


def test_trajectory_confirm_no_actua_dentro_de_la_banda():
    # Trayectoria que arranca dentro de la banda: no debe confirmar sola.
    line = Line(320, 0, 320, 480, "L1")
    cfg = CrossingConfig(trajectory_confirm=True, track_cooldown_s=0.0,
                         dedup_seconds=0.0)
    engine = CrossingEngine([line], cfg)

    def frame(x):
        f = np.zeros((480, 640, 3), np.uint8)
        cv2.rectangle(f, (x, 200), (x + 40, 240), (255, 255, 255), -1)
        return f

    for _ in range(20):
        engine.process(frame(0), 0.0)
    events = []
    # Centro 320 (en la línea) -> 360 (fuera): no hay dos lados fuera.
    for i, x in enumerate((280, 300, 360)):
        events.extend(engine.process(frame(x), 1.0 + i * 0.2))
    # x=280 centro 300 (izq), x=300 centro 320 (banda), x=360 centro 380.
    assert events == []


# -- 3. Confirmar pendiente al morir el track ------------------------------

def test_confirm_on_death_emite_el_cruce_sin_segunda_lectura():
    for fps in NEW_FPS:
        base = _run("sale_de_plano_tras_cruzar", fps)
        assert base["detected"] == 0
        res = _run("sale_de_plano_tras_cruzar", fps,
                   confirm_on_death=True)
        ok, det, *_ = _evaluate(CASES["sale_de_plano_tras_cruzar"], res)
        assert ok and det == 1, f"{fps}: {res['events']}"


def test_confirm_on_death_respeta_min_frames():
    for fps in NEW_FPS:
        res = _run("sale_de_plano_tras_cruzar", fps,
                   confirm_on_death=True,
                   confirm_on_death_min_frames=100)
        assert res["detected"] == 0


def test_confirm_on_death_no_dispara_oscilacion_ni_ruido():
    for fps in NEW_FPS:
        res = _run("parada_oscilando", fps,
                   confirm_on_death=True, trajectory_confirm=True,
                   seed_side=True)
        assert res["detected"] == 0, f"{fps}: {res['events']}"


# -- 4. Semilla de lado al nacer -------------------------------------------

def test_seed_side_recupera_cruce_de_track_nacido_en_la_banda():
    for fps in NEW_FPS:
        base = _run("nace_en_la_linea", fps)
        assert base["detected"] == 0
        res = _run("nace_en_la_linea", fps, seed_side=True)
        ok, det, *_ = _evaluate(CASES["nace_en_la_linea"], res)
        assert ok and det == 1, f"{fps}: {res['events']}"


def test_seed_side_no_fija_lado_si_dist_es_cero():
    line = Line(320, 0, 320, 480, "L1")
    cfg = CrossingConfig(seed_side=True, track_cooldown_s=0.0)
    engine = CrossingEngine([line], cfg)

    def frame(x):
        f = np.zeros((480, 640, 3), np.uint8)
        # Lado par (40 px) para que el centro del bbox caiga en x+20 exacto.
        cv2.rectangle(f, (x, 200), (x + 39, 239), (255, 255, 255), -1)
        return f

    for _ in range(20):
        engine.process(frame(0), 0.0)
    # Primer fotograma del objeto exactamente centrado en x=320 (dist=0).
    engine.process(frame(300), 1.0)
    assert engine.tracks
    assert engine.tracks[0].prev_canvas[0] == 320.0
    assert "L1" not in engine.tracks[0].stable
    # Luego aparece a la derecha: fija lado derecho (no cuenta como cruce).
    events = []
    for i, x in enumerate((420, 420)):
        events.extend(engine.process(frame(x), 1.2 + i * 0.2))
    assert events == []


# -- 5. Cooldown por dirección y desplazamiento ----------------------------

def test_entra_se_para_y_sale_rapido_con_directional():
    for fps in NEW_FPS:
        base = _run("entra_se_para_y_sale_rapido", fps)
        assert base["detected"] == 1
        assert base["stats"]["rejected_static"] == 1
        res = _run("entra_se_para_y_sale_rapido", fps,
                   cooldown_mode="directional")
        ok, det, *_ = _evaluate(CASES["entra_se_para_y_sale_rapido"], res)
        assert ok and det == 2, f"{fps}: {res['events']} {res['by_direction']}"
        assert res["by_direction"] == {1: 1, 2: 1}


def test_directional_exige_desplazamiento_minimo_configurable():
    for fps in NEW_FPS:
        res = _run("entra_se_para_y_sale_rapido", fps,
                   cooldown_mode="directional",
                   cooldown_move_factor=10.0)
        assert res["detected"] == 1
        assert res["stats"]["rejected_static"] == 1


def test_directional_no_resucita_oscilacion_en_el_mismo_track():
    cfg = CrossingConfig(track_cooldown_s=60.0, dedup_seconds=0.0,
                         cooldown_mode="directional")
    line = Line(320, 0, 320, 480, "L1")
    engine = CrossingEngine([line], cfg)

    def frame(x):
        f = np.zeros((480, 640, 3), np.uint8)
        cv2.rectangle(f, (x, 200), (x + 40, 240), (255, 255, 255), -1)
        return f

    for _ in range(20):
        engine.process(frame(0), 0.0)
    events = []
    ts = 1.0
    for _ciclo in range(3):
        for x in (360, 360, 360, 360):
            events.extend(engine.process(frame(x), ts))
            ts += 1.0
        for x in (280, 280, 280, 280):
            events.extend(engine.process(frame(x), ts))
            ts += 1.0
    assert len(events) == 1


# -- Config / env -----------------------------------------------------------

def test_defaults_logica_no_cambian_produccion(tmp_path):
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.point_mode == "center"
    assert cfg.trajectory_confirm is False
    assert cfg.confirm_on_death is False
    assert cfg.confirm_on_death_min_frames == 3
    assert cfg.seed_side is False
    assert cfg.cooldown_mode == "track"
    assert cfg.cooldown_move_factor == 2.0


def test_from_env_flags_logica(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_CRUCE_POINT=feet\n"
        "RF_CRUCE_TRAJECTORY_CONFIRM=1\n"
        "RF_CRUCE_CONFIRM_ON_DEATH=true\n"
        "RF_CRUCE_CONFIRM_ON_DEATH_MIN_FRAMES=5\n"
        "RF_CRUCE_SEED_SIDE=yes\n"
        "RF_CRUCE_COOLDOWN_MODE=directional\n"
        "RF_CRUCE_COOLDOWN_MOVE_FACTOR=2.5\n",
        encoding="utf-8",
    )
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.point_mode == "feet"
    assert cfg.trajectory_confirm is True
    assert cfg.confirm_on_death is True
    assert cfg.confirm_on_death_min_frames == 5
    assert cfg.seed_side is True
    assert cfg.cooldown_mode == "directional"
    assert cfg.cooldown_move_factor == 2.5


def test_from_env_valores_invalidos_dejan_default(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_CRUCE_POINT=otro\n"
        "RF_CRUCE_COOLDOWN_MODE=otro\n",
        encoding="utf-8",
    )
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.point_mode == "center"
    assert cfg.cooldown_mode == "track"
