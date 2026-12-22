"""COR-01: validacion estricta de LAT-01 (T-COR01-13..T-COR01-29).

Pruebas NEGATIVAS del validador: latencia fisica fuera de umbral, valores
invalidos, evidencia incompleta, cobertura insuficiente, perfil incoherente y
evidencia de otra camara/perfil/revision must ser rechazados.
"""
import os
import sys

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)

from josvision_lab.realtime import (  # noqa: E402
    make_physical_calibration, make_screen_loopback_calibration,
    validate_lat01_attempt, validate_physical_calibration,
)

CAM = {"source": "rf", "instance": "laboral", "id": "1", "name": "Pasillo"}
PROFILE = {"id": "GENERAL_REALTIME", "version": "general-realtime/1",
           "input_fps_min": 20.0, "perception_fps_min": 20.0,
           "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_age_ms": 300.0,
           "max_gap_ms": 250.0, "min_quality": 0.5, "certifies_realtime": True}
REV = "revL"


def _cal(**over):
    kw = dict(camera=CAM, profile=PROFILE, revision=REV, p50_ms=40.0, p95_ms=75.0,
              p99_ms=90.0, samples=60, uncertainty_ms=5.0)
    kw.update(over)
    return make_physical_calibration(**kw)


def _record(**over):
    metrics = {"samples": 60, "p50_ms": 45.0, "p95_ms": 80.0, "p99_ms": 110.0,
               "input_fps": 30.0, "analyzed_fps": 28.0, "visual_fps": 28.0,
               "quality": 0.8, "max_age_ms": 150.0, "max_gap_ms": 120.0,
               "identity_mismatches": 0, "expired_used": 0, "profile_satisfied": True,
               "duration_s": 30.0, "presented_frames": 60, "distributed_frames": 60}
    metrics.update(over.pop("metrics", {}))
    rec = {
        "scope": "rf", "camera": dict(CAM), "source_kind": "mjpeg_http", "source_real": True,
        "provider": {"name": "mediapipe-pose-server", "is_real": True},
        "profile": dict(PROFILE), "revision": REV, "metrics": metrics,
        "diagnostics": {"confirmed": [], "suspected": []},
        "coverage_state": "OK", "timing_known": True, "duration_s": 30.0,
        "physical_latency": _cal(),
    }
    rec.update(over)
    return rec


def _val(rec):
    return validate_lat01_attempt(rec, expected_revision=REV, camera_ref=CAM)


def _with_cal(**over):
    rec = _record()
    rec["physical_latency"] = _cal(**over)
    return rec


# --- T-COR01-13..T-COR01-19: umbral de latencia fisica ---------------------

def test_physical_latency_thresholds():
    # 75 ms: valido con el resto conforme
    assert _val(_with_cal(p50_ms=40, p95_ms=75, p99_ms=90))["eligible"] is True
    # 100 ms: valido en el limite del perfil
    out = _val(_with_cal(p50_ms=50, p95_ms=100, p99_ms=120))
    assert out["eligible"] is True, out
    # 101 ms: rechazado
    out = _val(_with_cal(p50_ms=50, p95_ms=101, p99_ms=140))
    assert out["eligible"] is False and "physical_p95_exceeds_profile" in out["reasons"]
    # 500 ms: rechazado
    out = _val(_with_cal(p50_ms=100, p95_ms=500, p99_ms=600))
    assert out["eligible"] is False and "physical_p95_exceeds_profile" in out["reasons"]
    # 1500 ms: rechazado (AUD-14)
    out = _val(_with_cal(p50_ms=100, p95_ms=1500, p99_ms=1600))
    assert out["eligible"] is False and "physical_p95_exceeds_profile" in out["reasons"]


def test_p99_over_limit_rejected_even_if_p95_ok():
    out = _val(_with_cal(p50_ms=40, p95_ms=80, p99_ms=200))
    assert out["eligible"] is False and "physical_p99_exceeds_profile" in out["reasons"]


def test_invalid_physical_values_rejected():
    for bad in (-5.0, float("nan"), float("inf"), "75", True, None):
        rec = _record()
        rec["physical_latency"] = {**_cal(), "p95_ms": bad}
        # firma invalida tras alterar el campo (ademas del valor invalido)
        rec["physical_latency"] = {
            k: v for k, v in rec["physical_latency"].items() if k != "integrity"}
        rec["physical_latency"]["integrity"] = {"alg": "sha256", "value": "x"}
        out = _val(rec)
        assert out["eligible"] is False, bad
        assert "physical_p95_invalid" in out["reasons"], (bad, out["reasons"])
    # evidencia ausente
    rec = _record(physical_latency=None)
    out = _val(rec)
    assert out["eligible"] is False and "physical_latency_not_measured" in out["reasons"]


def test_integrity_tampering_rejected():
    cal = _cal()
    cal["p95_ms"] = 50.0  # alterado tras sellar
    rec = _record(physical_latency=cal)
    out = _val(rec)
    assert out["eligible"] is False and "physical_integrity_mismatch" in out["reasons"]


def test_browser_confirmation_is_not_physical():
    rec = _record(physical_latency={"status": "measured", "source": "browser_confirmation",
                                    "p95_ms": 50.0})
    out = _val(rec)
    assert out["eligible"] is False
    assert "physical_latency_not_external" in out["reasons"]


# --- T-COR01-20..T-COR01-22: visual, cobertura y perfil ---------------------

def test_visual_fps_unknown_not_eligible():
    out = _val(_record(metrics={"visual_fps": None}))
    assert out["eligible"] is False and "visual_fps_unknown" in out["reasons"]
    out2 = _val(_record(metrics={"visual_fps": 5.0}))
    assert out2["eligible"] is False and "profile_thresholds_not_met" in out2["reasons"]
    out3 = _val(_record(metrics={"presented_frames": 0}))
    assert out3["eligible"] is False and "visual_fps_unknown" in out3["reasons"]


def test_coverage_insufficient_rejected():
    out = _val(_record(coverage_state="INSUFFICIENT_COVERAGE"))
    assert out["eligible"] is False and "coverage_not_ok" in out["reasons"]


def test_profile_declared_satisfied_but_metrics_out_of_threshold_rejected():
    # el cliente/servidor declara profile_satisfied=True pero los numeros incumplen
    out = _val(_record(metrics={"p95_ms": 180.0, "p99_ms": 190.0}))
    assert out["eligible"] is False
    assert "profile_thresholds_not_met" in out["reasons"]
    assert "profile_inconsistent" in out["reasons"]
    out2 = _val(_record(metrics={"analyzed_fps": 5.0}))
    assert out2["eligible"] is False and "profile_thresholds_not_met" in out2["reasons"]


def test_duration_and_samples_required():
    out = _val(_record(duration_s=5.0))
    assert out["eligible"] is False and "duration_insufficient" in out["reasons"]
    out2 = _val(_record(metrics={"samples": 3}))
    assert out2["eligible"] is False and "evidence_insufficient" in out2["reasons"]


# --- T-COR01-23 / 28 / 29: otra camara, perfil o revision -------------------

def test_calibration_of_another_camera_profile_or_revision_rejected():
    other_cam = {"source": "ojos", "instance": "ojos", "id": "1", "name": "Otra"}
    rec = _record(physical_latency=_cal(camera=other_cam))
    out = _val(rec)
    assert out["eligible"] is False and "physical_camera_mismatch" in out["reasons"]
    # misma id numerica en otra instancia tampoco vale
    other_prof = {"id": "FAST_GESTURES", "version": "fast-gestures/1"}
    rec2 = _record(physical_latency=_cal(profile=other_prof))
    assert "physical_profile_mismatch" in _val(rec2)["reasons"]
    rec3 = _record(physical_latency=_cal(revision="revVieja"))
    assert "physical_revision_mismatch" in _val(rec3)["reasons"]


def test_record_from_other_session_camera_or_revision_rejected():
    out = _val(_record(revision="revVieja"))
    assert out["eligible"] is False and "session_revision_mismatch" in out["reasons"]
    other_cam = {"source": "ojos", "instance": "ojos", "id": "9", "name": "Otra"}
    out2 = validate_lat01_attempt(_record(camera=other_cam), expected_revision=REV,
                                  camera_ref=CAM)
    assert "session_camera_mismatch" in out2["reasons"]


# --- T-COR01-25 / 26 / 27: ruta positiva controlada -------------------------

def test_positive_route_controlled_fixture_and_incomplete_evidence():
    out = _val(_record())
    assert out["eligible"] is True, out
    assert out["physical_p95_ms"] == 75.0
    # 1500 ms en la misma ruta positiva -> rechazado
    bad = _val(_with_cal(p50_ms=100, p95_ms=1500, p99_ms=1600))
    assert bad["eligible"] is False
    # evidencia incompleta no se completa con ceros favorables
    incomplete = _record(metrics={"visual_fps": None, "presented_frames": None,
                                  "max_gap_ms": None})
    out3 = _val(incomplete)
    assert out3["eligible"] is False


def test_simulated_provider_never_certifies_real_ai():
    out = _val(_record(provider={"name": "simulated-pose", "is_real": False}))
    assert out["eligible"] is False and "provider_not_real" in out["reasons"]
    out2 = _val(_record(provider={"name": "simulated-pose", "is_real": True}))
    assert out2["eligible"] is False and "provider_not_real" in out2["reasons"]


# --- screen_loopback_flash: calibracion en bucle con una sola pantalla ------

def _loopback_cal(latencies, refresh=12.0, **over):
    pairs = [(i * 2000.0, i * 2000.0 + float(lat)) for i, lat in enumerate(latencies)]
    kw = dict(camera=CAM, profile=PROFILE, revision=REV, display_refresh_ms=refresh)
    kw.update(over)
    return make_screen_loopback_calibration(pairs, **kw)


def _manual_loopback(**over):
    kw = dict(camera=CAM, profile=PROFILE, revision=REV, p50_ms=40.0, p95_ms=75.0,
              p99_ms=90.0, samples=25, uncertainty_ms=12.0,
              method="screen_loopback_flash", display_refresh_ms=12.0,
              source="screen_loopback_measurement")
    kw.update(over)
    return make_physical_calibration(**kw)


def _validate_cal(cal):
    return validate_physical_calibration(cal, camera=CAM, profile=PROFILE,
                                         expected_revision=REV)


def test_screen_loopback_flash_accepted_and_bounded_by_profile():
    cal = _loopback_cal([40.0] * 25, refresh=12.0)
    res = _validate_cal(cal)
    assert res["ok"] is True, res
    assert cal["method"] == "screen_loopback_flash"
    assert cal["source"] == "screen_loopback_measurement"
    assert cal["samples"] == 25
    assert cal["uncertainty_ms"] == 12.0
    # p95 por encima del perfil (150 > 100) -> rechazado
    over = _loopback_cal([150.0] * 25, refresh=12.0)
    res_over = _validate_cal(over)
    assert res_over["ok"] is False
    assert "physical_p95_exceeds_profile" in res_over["reasons"]


def test_screen_loopback_flash_rejects_bad_samples_refresh_uncertainty_source():
    # menos de 20 pares validos: el constructor lanza ValueError
    with pytest.raises(ValueError):
        _loopback_cal([40.0] * 19, refresh=12.0)
    # y el validador rechaza pocas muestras en una calibracion firmada
    res = _validate_cal(_manual_loopback(samples=10))
    assert "physical_samples_insufficient" in res["reasons"]
    # refresco ausente o fuera de [4, 100]
    for bad in (None, 3.0, 101.0, float("nan"), "16"):
        res = _validate_cal(_manual_loopback(display_refresh_ms=bad))
        assert "physical_display_refresh_invalid" in res["reasons"], bad
        assert res["ok"] is False
    # incertidumbre menor que el refresco de pantalla
    res = _validate_cal(_manual_loopback(display_refresh_ms=16.0, uncertainty_ms=10.0))
    assert "physical_uncertainty_invalid" in res["reasons"]
    assert res["ok"] is False
    # source incorrecto en ambos sentidos
    res = _validate_cal(_manual_loopback(source="external_calibration"))
    assert "physical_latency_not_external" in res["reasons"]
    res = _validate_cal(make_physical_calibration(
        camera=CAM, profile=PROFILE, revision=REV, p50_ms=40.0, p95_ms=75.0,
        p99_ms=90.0, samples=25, uncertainty_ms=5.0,
        method="flash_external_camera", source="screen_loopback_measurement"))
    assert "physical_latency_not_external" in res["reasons"]


def test_make_screen_loopback_calibration_percentiles_and_invalid_count():
    import math
    lats = [float(v) for v in range(10, 41, 2)] + [45.0, 50.0, 55.0, 60.0, 70.0]  # 21 validos
    pairs = [(i * 2000.0, i * 2000.0 + lat) for i, lat in enumerate(lats)]
    # pares invalidos: reloj no finito, negativo, >5000 y estructura rota
    pairs += [("x", 10.0), (100.0, None), (5000.0, 4999.0),
              (1000.0, 7000.0), (float("nan"), 10.0), (1.0, 2.0, 3.0)]
    cal = make_screen_loopback_calibration(
        pairs, camera=CAM, profile=PROFILE, revision=REV,
        display_refresh_ms=16.4, operator_reference="op-loop")
    assert cal["samples"] == len(lats)
    assert cal["operator_reference"] == "op-loop"
    assert cal["method"] == "screen_loopback_flash"
    assert cal["source"] == "screen_loopback_measurement"
    assert cal["uncertainty_ms"] == 16.4
    ordered = sorted(lats)

    def nearest(p):
        i = min(len(ordered) - 1, max(0, math.ceil((p / 100.0) * len(ordered)) - 1))
        return round(ordered[i], 3)

    assert cal["p50_ms"] == nearest(50)
    assert cal["p95_ms"] == nearest(95)
    assert cal["p99_ms"] == nearest(99)
    # con solo 19 validos + invalidos sigue rechazando
    with pytest.raises(ValueError):
        make_screen_loopback_calibration(
            pairs[:19] + [("x", 10.0), (1.0, 9000.0)],
            camera=CAM, profile=PROFILE, revision=REV, display_refresh_ms=16.0)


def test_valid_calibration_covers_source_timing_unknown():
    cal = _loopback_cal([40.0] * 25, refresh=12.0)
    base_metrics = {"profile_satisfied": False}
    verdict_timing = {"profile_id": "GENERAL_REALTIME",
                      "profile_version": "general-realtime/1",
                      "satisfied": False, "reasons": ["source_timing_unknown"]}
    rec = _record(timing_known=False, metrics=base_metrics,
                  profile_verdict=verdict_timing, physical_latency=cal)
    out = _val(rec)
    assert out["eligible"] is True, out
    assert out["checks"]["timing_covered_by_calibration"] is True
    assert "source_timing_unknown" not in out["reasons"]
    assert "profile_not_satisfied" not in out["reasons"]
    # tambien cubre not_measured:source_timing_known
    rec2 = _record(timing_known=False, metrics=base_metrics,
                   profile_verdict={**verdict_timing,
                                    "reasons": ["not_measured:source_timing_known"]},
                   physical_latency=cal)
    assert _val(rec2)["eligible"] is True
    # sin calibracion fisica valida, timing_known=False sigue rechazando
    rec3 = _record(timing_known=False,
                   metrics={"profile_satisfied": True},
                   profile_verdict=verdict_timing,
                   physical_latency={"status": "SIN MEDIR"})
    out3 = _val(rec3)
    assert out3["eligible"] is False
    assert "source_timing_unknown" in out3["reasons"]
    # un veredicto con una razon NO de timing no lo cubre la calibracion
    rec4 = _record(timing_known=False, metrics=base_metrics,
                   profile_verdict={**verdict_timing,
                                    "reasons": ["source_timing_unknown", "p95_ms_over_budget"]},
                   physical_latency=cal)
    out4 = _val(rec4)
    assert out4["eligible"] is False
    assert "profile_not_satisfied" in out4["reasons"]
