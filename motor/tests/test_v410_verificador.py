#!/usr/bin/env python3
"""RF V4.10 — verificador automático: no PASS global con evidencia insuficiente."""
import json

from motor.audit.verificar_v410 import (
    FAIL,
    INSUFFICIENT,
    PASS,
    verificar,
)


def _status(tmp_path, **hq):
    src = {
        "sha": "abc1234", "generation": "1-g",
        "hq_history": {
            "enabled": True, "camaras": 3, "taps": 0,
            "buffers": 3,
            "counters": {"hq_pass_requests": 2, "hq_windows_queued": 2,
                         "hq_snapshots_ok": 2, "hq_frames_decoded": 28,
                         "hq_detector_calls": 28, "hq_detector_ok_faces": 21,
                         "hq_candidates_delivered": 2},
            "window_missing": {},
            "jpeg_sources": {"1": {"entries": 10, "accepted": 10}},
            "salud_por_camara": {"1": "HEALTHY"},
            "por_camara": {},
        },
    }
    src["hq_history"].update(hq)
    p = tmp_path / "status.json"
    p.write_text(json.dumps(src))
    return str(p)


def test_entorno_sano_es_pass_si_matriz_completa(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps({
        "requirements": [{"id": "D01", "estado": "PRODUCTION_VERIFIED"},
                         {"id": "D02", "estado": "UNIT_VERIFIED"}]}))
    res = verificar(str(run), [_status(tmp_path)])
    assert res["resultado"] == PASS, res


def test_detector_no_ejecutado_es_fail(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps({
        "requirements": [{"id": "D01", "estado": "PRODUCTION_VERIFIED"}]}))
    p = _status(tmp_path, counters={
        "hq_pass_requests": 2, "hq_frames_decoded": 28,
        "hq_detector_calls": 0, "hq_candidates_delivered": 0})
    res = verificar(str(run), [p])
    assert res["resultado"] == FAIL
    ck = {c["id"]: c["result"] for c in res["entornos"][0]["checks"]}
    assert ck["detector_ejecutado"] == FAIL


def test_no_pass_global_con_evidencia_insuficiente(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps({
        "requirements": [{"id": "D01", "estado": "PRODUCTION_VERIFIED"},
                         {"id": "D03", "estado": "PENDING"}]}))
    res = verificar(str(run), [_status(tmp_path)])
    assert res["resultado"] == INSUFFICIENT


def test_sin_matriz_es_insuficiente_no_pass(tmp_path):
    res = verificar(str(tmp_path / "noexiste"), [_status(tmp_path)])
    assert res["resultado"] == INSUFFICIENT
