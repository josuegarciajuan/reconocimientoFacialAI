"""Calibracion en bucle (screen_loopback_flash): persistencia, inyeccion y HTTP."""
import json
import os
import urllib.error
import urllib.request

import pytest

from josvision_lab.labui.server import LabUiServer
from josvision_lab.labui.store import LabError, LabStore, default_state_path
from josvision_lab.realtime import (
    RuntimeRegistry, make_screen_loopback_calibration,
)

CAM = {"source": "rf", "instance": "laboral", "id": "1", "name": "Pasillo"}
OTHER_CAM = {"source": "ojos", "instance": "ojos", "id": "9", "name": "Otra"}
PROFILE = {"id": "GENERAL_REALTIME", "version": "general-realtime/1",
           "input_fps_min": 20.0, "perception_fps_min": 20.0,
           "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_age_ms": 300.0,
           "max_gap_ms": 250.0, "min_quality": 0.5, "certifies_realtime": True}
REV = "revL"


def _pairs(lat=40.0, n=30):
    return [[i * 2000.0, i * 2000.0 + lat] for i in range(n)]


def _loopback(camera=None, revision=REV, lat=40.0, refresh=12.0):
    return make_screen_loopback_calibration(
        [(p[0], p[1]) for p in _pairs(lat=lat)],
        camera=camera or CAM, profile=PROFILE, revision=revision,
        display_refresh_ms=refresh, operator_reference="op-test")


def _session_record(registry, *, camera=None, revision=REV, with_cal=False):
    cam = camera or CAM
    metrics = {"samples": 60, "p50_ms": 45.0, "p95_ms": 80.0, "p99_ms": 110.0,
               "input_fps": 30.0, "analyzed_fps": 28.0, "visual_fps": 28.0,
               "quality": 0.8, "max_age_ms": 150.0, "max_gap_ms": 120.0,
               "identity_mismatches": 0, "expired_used": 0,
               "profile_satisfied": False,
               "duration_s": 30.0, "presented_frames": 60, "distributed_frames": 60}
    record = {
        "scope": cam.get("source"), "camera": dict(cam),
        "source_kind": "mjpeg_http", "source_real": True,
        "provider": {"name": "mediapipe-pose-server", "is_real": True},
        "profile": dict(PROFILE), "revision": revision, "metrics": metrics,
        "diagnostics": {"confirmed": [], "suspected": []},
        "coverage_state": "OK", "timing_known": False, "duration_s": 30.0,
        "profile_verdict": {"profile_id": "GENERAL_REALTIME",
                            "profile_version": "general-realtime/1",
                            "satisfied": False,
                            "reasons": ["source_timing_unknown"]},
    }
    if with_cal:
        record["physical_latency"] = _loopback(camera=cam, revision=revision)
    return registry.register(record)


def _to_gl(store):
    store.gate_ready("G1", revision="rev1", checks=["pytest"])
    for cid in ("PER-01", "PER-02", "PER-03"):
        a = store.record_attempt(cid, outcome="passed", notes="ok")
        store.decide(cid, decision="accepted", note="ok", attempt_id=a["id"])
    store.gate_ready("GL", revision=REV, checks=["pytest"])


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read().decode("utf-8")


def _post(url, obj):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post_error(url, obj):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(url, obj)
    return exc.value.code, json.loads(exc.value.read().decode("utf-8"))["error"]["code"]


def test_store_persists_calibration_and_injects_it_without_mutating_record(tmp_path):
    registry = RuntimeRegistry()
    store = LabStore(default_state_path(str(tmp_path)), runtime=registry)
    _to_gl(store)
    cal = store.record_calibration(_loopback(), camera=CAM, profile=PROFILE, revision=REV)
    assert cal["method"] == "screen_loopback_flash"
    raw_state = json.loads(open(default_state_path(str(tmp_path)), encoding="utf-8").read())
    assert len(raw_state["calibrations"]) == 1
    # una sesion nueva sin calibracion propia, con timing desconocido, hereda la
    # calibracion persistida de la misma camara/perfil/revision
    rec = _session_record(registry, camera=CAM, revision=REV, with_cal=False)
    attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                                   runtime_session_id=rec["session_id"], notes="ok")
    assert attempt["validation"]["eligible"] is True, attempt["validation"]
    assert attempt["validation"]["physical_p95_ms"] == 40.0
    # el registro autoritativo de la sesion NO se muta al inyectar
    assert registry.get(rec["session_id"]).get("physical_latency") is None


def test_store_does_not_inject_calibration_for_other_camera_or_revision(tmp_path):
    registry = RuntimeRegistry()
    store = LabStore(default_state_path(str(tmp_path)), runtime=registry)
    _to_gl(store)
    store.record_calibration(_loopback(), camera=CAM, profile=PROFILE, revision=REV)
    # otra camara: no hereda (falla ademas la camara de sesion frente a camera_ref)
    rec_other = _session_record(registry, camera=OTHER_CAM, revision=REV)
    a1 = store.record_attempt("LAT-01", outcome="passed", mode="camera",
                              camera=OTHER_CAM,
                              runtime_session_id=rec_other["session_id"])
    assert "physical_latency_not_measured" in a1["validation"]["reasons"]
    assert a1["validation"]["physical_p95_ms"] is None
    # otra revision: no coincidencia exacta -> no hereda
    rec_rev = _session_record(registry, camera=CAM, revision="revOther")
    a2 = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                              runtime_session_id=rec_rev["session_id"])
    assert "physical_latency_not_measured" in a2["validation"]["reasons"]
    assert "session_revision_mismatch" in a2["validation"]["reasons"]


def test_store_loads_legacy_state_without_calibrations(tmp_path):
    path = default_state_path(str(tmp_path))
    old = {"schema": "josvision.lab-state/1", "created_at": "2026-01-01T00:00:00Z",
           "gates": {}, "attempts": [], "decisions": [], "invalidations": {}}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(old, fh)
    store = LabStore(path, runtime=RuntimeRegistry())
    assert store.status({})["current_gate"] == "G1"
    store.record_calibration(_loopback(), camera=CAM, profile=PROFILE, revision=REV)
    fresh = json.loads(open(path, encoding="utf-8").read())
    assert len(fresh["calibrations"]) == 1


def test_http_calibration_endpoint_persists_and_attaches(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        rec = srv.app.registry.register(
            {"camera": dict(CAM), "profile": dict(PROFILE), "revision": REV})
        sid = rec["session_id"]
        code, resp = _post(srv.url + f"/api/realtime/sessions/{sid}/calibration", {
            "pairs": _pairs(lat=40.0, n=30), "display_refresh_ms": 16.7,
            "operator_reference": "ui-test"})
        assert code == 200 and resp["ok"] is True
        cal = resp["calibration"]
        assert cal["method"] == "screen_loopback_flash"
        assert cal["source"] == "screen_loopback_measurement"
        assert cal["samples"] == 30
        assert cal["uncertainty_ms"] >= cal["display_refresh_ms"]
        assert cal["operator_reference"] == "ui-test"
        assert resp["validation"]["ok"] is True
        # adjunta a la sesion y persiste en estado
        assert srv.app.registry.get(sid)["physical_latency"]["method"] == "screen_loopback_flash"
        state = json.loads(open(default_state_path(str(tmp_path)), encoding="utf-8").read())
        assert len(state["calibrations"]) == 1
        # GET latest
        code, raw = _get(srv.url + "/api/calibration/latest?source=rf&instance=laboral&id=1"
                         "&profile_id=GENERAL_REALTIME&profile_version=general-real-time/1"
                         "&revision=revL")
        assert code == 200 and json.loads(raw)["calibration"] is None
        code, raw = _get(srv.url + "/api/calibration/latest?source=rf&instance=laboral&id=1"
                         "&profile_id=GENERAL_REALTIME&profile_version=general-realtime/1"
                         "&revision=revL")
        assert code == 200 and json.loads(raw)["calibration"]["samples"] == 30
    finally:
        srv.stop()


def test_http_calibration_endpoint_errors(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        code, err = _post_error(srv.url + "/api/realtime/sessions/no-existe/calibration",
                                {"pairs": _pairs(), "display_refresh_ms": 16.0})
        assert code == 404 and err == "SESSION_UNKNOWN"
        rec = srv.app.registry.register(
            {"camera": dict(CAM), "profile": dict(PROFILE), "revision": REV})
        url = srv.url + f"/api/realtime/sessions/{rec['session_id']}/calibration"
        code, err = _post_error(url, {"pairs": _pairs(n=19), "display_refresh_ms": 16.0})
        assert code == 400 and err == "CALIBRATION_INVALID"
        # rechazos de validacion fisica ya no son 400: 200 ok:false con evidencia
        code, resp = _post(url, {"pairs": _pairs(), "display_refresh_ms": 2.0})
        assert code == 200 and resp["ok"] is False
        assert "physical_display_refresh_invalid" in resp["reasons"]
        code, resp = _post(url, {"pairs": _pairs(lat=150.0), "display_refresh_ms": 16.0})
        assert code == 200 and resp["ok"] is False
    finally:
        srv.stop()


def test_http_calibration_rejected_returns_200_with_metrics_and_records_attempt(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        rec = srv.app.registry.register({
            "camera": dict(CAM), "profile": dict(PROFILE), "revision": REV,
            "timing_known": False,
            "metrics": {
                "samples": 60, "p50_ms": 45.0, "p95_ms": 180.0, "p99_ms": 260.0,
                "input_fps": 30.0, "analyzed_fps": 28.0, "duration_s": 30.0},
        })
        sid = rec["session_id"]
        code, resp = _post(srv.url + f"/api/realtime/sessions/{sid}/calibration", {
            "pairs": _pairs(lat=160.0, n=30), "display_refresh_ms": 16.0,
            "operator_reference": "ui-rechazo"})
        assert code == 200
        assert resp["ok"] is False
        assert "physical_p95_exceeds_profile" in resp["reasons"]
        assert "physical_p99_exceeds_profile" in resp["reasons"]
        cal = resp["calibration"]
        assert cal["method"] == "screen_loopback_flash"
        assert cal["p50_ms"] == 160.0
        assert cal["p95_ms"] == 160.0
        assert cal["p99_ms"] == 160.0
        internal = resp["internal"]
        assert internal["p50_ms"] == 45.0
        assert internal["p95_ms"] == 180.0
        assert internal["p99_ms"] == 260.0
        assert internal["input_fps"] == 30.0
        assert internal["analyzed_fps"] == 28.0
        assert internal["samples"] == 60
        assert internal["duration_s"] == 30.0
        assert internal["timing_known"] is False
        # se persiste como intento de calibracion aunque no se acepte
        state = json.loads(open(default_state_path(str(tmp_path)), encoding="utf-8").read())
        assert state["calibrations"] == []
        assert len(state["calibration_attempts"]) == 1
        row = state["calibration_attempts"][0]
        assert row["ok"] is False
        assert row["reasons"] == resp["reasons"]
        assert row["camera"]["id"] == CAM["id"]
        assert row["profile"]["id"] == PROFILE["id"]
        assert row["revision"] == REV
        assert row["p50_ms"] == 160.0 and row["p95_ms"] == 160.0 and row["p99_ms"] == 160.0
        assert row["samples"] == 30
        assert row["display_refresh_ms"] == 16.0
        assert row["method"] == "screen_loopback_flash"
        # status() tambien lo expone
        _, raw_status = _get(srv.url + "/api/status")
        status = json.loads(raw_status)
        assert status["calibration_attempts"][0]["ok"] is False
    finally:
        srv.stop()


def test_http_calibration_accepted_persists_calibrations_and_attempts(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        rec = srv.app.registry.register(
            {"camera": dict(CAM), "profile": dict(PROFILE), "revision": REV})
        sid = rec["session_id"]
        code, resp = _post(srv.url + f"/api/realtime/sessions/{sid}/calibration", {
            "pairs": _pairs(lat=40.0, n=30), "display_refresh_ms": 16.0,
            "operator_reference": "ui-ok"})
        assert code == 200 and resp["ok"] is True
        assert resp["reasons"] == []
        assert "internal" in resp
        state = json.loads(open(default_state_path(str(tmp_path)), encoding="utf-8").read())
        assert len(state["calibrations"]) == 1
        assert len(state["calibration_attempts"]) == 1
        row = state["calibration_attempts"][0]
        assert row["ok"] is True and row["reasons"] == []
        assert row["p95_ms"] == 40.0
        _, raw_status = _get(srv.url + "/api/status")
        status = json.loads(raw_status)
        assert status["calibration_attempts"][0]["ok"] is True
    finally:
        srv.stop()


def test_calibrate_page_and_lat01_link(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        code, page = _get(srv.url + "/calibrate")
        assert code == 200
        assert "Calibración de pantalla" in page
        assert "/rf/lab/assets/bench.js" in page
        assert "JVBench.normalizeCameras" in page
        assert "screen_loopback_flash" in page
        assert "createImageBitmap" in page and "createElement('canvas')" in page
        # la UI muestra metricas y razones tambien cuando el servidor rechaza (ok:false)
        assert "server.ok===false" in page
        assert "Razones:" in page
        assert "p50" in page and "internalHtml" in page
        assert "Latencias medidas" in page
        assert 'src="http' not in page and 'href="http' not in page
        code, lab = _get(srv.url)
        assert code == 200
        assert 'href="/rf/lab/calibrate"' in lab
        assert "Calibrar pantalla de latencia" in lab
    finally:
        srv.stop()
