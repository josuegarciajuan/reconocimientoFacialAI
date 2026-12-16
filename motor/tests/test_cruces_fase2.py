"""Tests de Fase 2: split de blobs, conteo de grupo y anchura aprendida."""
from __future__ import annotations

import json

import pytest

from motor.cruces import (
    CrossingConfig,
    CrossingEngine,
    Line,
    bbox_proj_width,
)
from motor.eval_cruces_suite import (
    CROSS_T,
    FPS_LIST,
    LINE,
    SPEED,
    build_cases,
    run_case,
)
from motor.tests.synth_cruces import iter_sequence, person_crossing_line

CASES = {c.name: c for c in build_cases()}


@pytest.mark.parametrize("fps", (1, 8))
def test_split_blob_doble_da_dos_cruces(fps):
    res = run_case(CASES["pegados_hombro_hombro"], fps, "spatial",
                   split_blobs=True)
    assert res["detected"] == 2
    assert res["stats"]["split_blobs"] > 0
    ys = sorted(round(e.y, 1) for e in res["events"])
    assert ys[0] < ys[1]


@pytest.mark.parametrize("fps", (1, 8))
def test_persona_ancha_sola_no_se_parte(fps):
    res = run_case(CASES["persona_ancha_sola"], fps, "spatial",
                   split_blobs=True)
    assert res["detected"] == 1
    assert not any(e.estimated for e in res["events"])


@pytest.mark.parametrize("fps", (1, 8))
def test_fragmento_con_split_sigue_dando_uno(fps):
    res = run_case(CASES["fragmento_2_blobs"], fps, "spatial",
                   split_blobs=True)
    assert res["detected"] == 1


def _wide_case(height: float):
    class _Case:
        name = "ancha"
        people = [person_crossing_line(LINE, lane_px=0.0, cross_t=CROSS_T,
                                       speed=SPEED, width=50.0,
                                       height=height, shape="ellipse")]
        expected = None
        expected_dirs = None
        flash = None
        duration_s = 3.0
    return _Case()


@pytest.mark.parametrize("fps", (1, 8))
def test_group_count_estima_n_cruces(fps):
    case = _wide_case(180.0)
    res = run_case(case, fps, "spatial", group_count=True)
    assert res["events"]
    bbox = res["events"][0].bbox
    w_proj = bbox_proj_width(bbox, LINE)
    n_esperado = min(4, int(round(w_proj / 60.0)))
    assert n_esperado >= 2
    assert res["detected"] == n_esperado
    assert res["stats"]["group_crossings"] == n_esperado
    assert all(e.group_member and e.estimated for e in res["events"])
    assert len({round(e.direction) for e in res["events"]}) == 1
    puntos = sorted(round(e.y, 1) for e in res["events"])
    assert len(set(puntos)) == n_esperado


def test_group_count_respeta_group_max():
    case = _wide_case(180.0)
    res = run_case(case, 8, "spatial", group_count=True, group_max=2)
    assert res["detected"] == 2
    assert all(e.group_member for e in res["events"])


def test_split_tiene_prioridad_sobre_group_count():
    res = run_case(CASES["pegados_hombro_hombro"], 8, "spatial",
                   split_blobs=True, group_count=True)
    assert res["detected"] == 2
    assert res["stats"]["group_crossings"] == 0
    assert all(not e.group_member for e in res["events"])


def test_mediana_movil_anchura_y_stats():
    cfg = CrossingConfig(dedup_mode="spatial", person_width_px=60.0)
    engine = CrossingEngine([LINE], cfg)
    for i in range(19):
        engine._record_width_sample("L1", 70.0 if i % 2 else 90.0)
    assert engine._effective_person_width("L1") == 60.0   # < 20 muestras
    assert engine.stats()["width_samples"]["L1"] == 19
    engine._record_width_sample("L1", 70.0)
    assert engine._effective_person_width("L1") == 80.0
    stats = engine.stats()
    assert stats["person_width_px"]["L1"] == 80.0
    assert stats["width_samples"]["L1"] == 20


def test_persistencia_anchura_atomica_y_tolerante(tmp_path):
    state = tmp_path / "width_state.json"
    cfg = CrossingConfig(dedup_mode="spatial", person_width_px=60.0)
    engine = CrossingEngine([LINE], cfg, width_state_path=str(state))
    for _ in range(20):
        engine._record_width_sample("L1", 75.0)
    assert state.is_file()
    data = json.loads(state.read_text(encoding="utf-8"))
    assert len(data["lines"]["L1"]) == 20

    engine2 = CrossingEngine([LINE], cfg, width_state_path=str(state))
    assert engine2._effective_person_width("L1") == 75.0
    assert engine2.stats()["width_samples"]["L1"] == 20

    # Fichero corrupto: se ignora sin romper.
    bad = tmp_path / "bad.json"
    bad.write_text("{esto no es json", encoding="utf-8")
    engine3 = CrossingEngine([LINE], cfg, width_state_path=str(bad))
    assert engine3._effective_person_width("L1") == 60.0

    # Ruta imposible (padre es un fichero): guardar no lanza.
    obstacle = tmp_path / "blocked"
    obstacle.write_text("x", encoding="utf-8")
    cfg_bad = CrossingConfig(dedup_mode="spatial",
                             width_state_path=str(obstacle / "state.json"))
    engine4 = CrossingEngine([LINE], cfg_bad)
    engine4._record_width_sample("L1", 80.0)
    assert engine4._effective_person_width("L1") == 60.0


def test_aprendizaje_integrado_en_paso_aislado(tmp_path):
    state = tmp_path / "state.json"
    cfg = CrossingConfig(dedup_mode="spatial", person_width_px=60.0)
    engine = CrossingEngine([LINE], cfg, width_state_path=str(state))
    case = CASES["1_persona"]
    for frame, ts in iter_sequence(
        LINE, case.people, fps=8, duration_s=case.duration_s,
        warmup_s=2.0, noise=5.0, seed=17,
    ):
        engine.process(frame, ts)
    stats = engine.stats()
    assert stats["width_samples"]["L1"] >= 1
    assert stats["person_width_px"]["L1"] > 0


def test_from_env_flags_fase2(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_CRUCE_DILATE_ITER=1\n"
        "RF_CRUCE_CLOSE_VERTICAL=1\n"
        "RF_CRUCE_SPLIT=1\n"
        "RF_CRUCE_SPLIT_MAX=2\n"
        "RF_CRUCE_GROUP_COUNT=true\n"
        "RF_CRUCE_GROUP_MAX=3\n"
        "RF_CRUCE_WIDTH_STATE=/tmp/estado_anchura.json\n",
        encoding="utf-8",
    )
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.dilate_iterations == 1
    assert cfg.vertical_close is True
    assert cfg.split_blobs is True
    assert cfg.split_max_parts == 2
    assert cfg.group_count is True
    assert cfg.group_max == 3
    assert cfg.width_state_path == "/tmp/estado_anchura.json"


def test_defaults_fase2_no_cambian_produccion(tmp_path):
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = CrossingConfig.from_env(str(tmp_path))
    assert cfg.dilate_iterations == 2
    assert cfg.vertical_close is False
    assert cfg.split_blobs is False
    assert cfg.split_max_parts == 3
    assert cfg.group_count is False
    assert cfg.group_max == 4
    assert cfg.width_state_path == ""


@pytest.mark.parametrize("dilate", (0, 1))
def test_dilate_reducido_conserva_casos_base(dilate):
    for name in ("1_persona", "2_0.5s_mismo_carril", "fragmento_2_blobs"):
        case = CASES[name]
        for fps in FPS_LIST:
            res = run_case(case, fps, "spatial", dilate_iterations=dilate)
            assert res["detected"] == case.expected, f"{name}@{fps} dilate={dilate}"
