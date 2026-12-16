"""Tests de la suite sintética de cruces (modo spatial y línea base time)."""
import pytest

from motor.eval_cruces_suite import (
    FPS_LIST,
    _evaluate,
    build_cases,
    run_case,
)

CASES = {c.name: c for c in build_cases()}
NON_INFO = [c for c in build_cases() if c.expected is not None]


@pytest.mark.parametrize("case", NON_INFO, ids=lambda c: c.name)
@pytest.mark.parametrize("fps", FPS_LIST)
def test_spatial_mode_passes_synthetic_suite(case, fps):
    res = run_case(case, fps, "spatial")
    ok, det, faltan, sobran, neto = _evaluate(case, res)
    assert ok, (
        f"{case.name}@{fps}fps: detectados={det} esperados={case.expected} "
        f"faltan={faltan} sobran={sobran} neto={neto} dirs={res['by_direction']} "
        f"stats={res['stats']}"
    )


@pytest.mark.parametrize("fps", (1, 8))
def test_time_mode_baseline_collapses_two_separated_people(fps):
    # Línea base documentada: el dedup temporal ciego pierde la segunda persona
    # separada 0,5 m aunque los blobs estén separados.
    res = run_case(CASES["2_0.5m_simultaneas"], fps, "time")
    assert res["detected"] == 1
    assert res["stats"]["rejected_dedup_time"] == 1


def test_time_mode_baseline_fails_all_two_person_cases_at_8fps():
    for name in ("2_1m_simultaneas", "2_0.5m_simultaneas",
                 "2_0.5s_mismo_carril", "2_sentidos_opuestos"):
        res = run_case(CASES[name], 8, "time")
        assert res["detected"] == 1, name
