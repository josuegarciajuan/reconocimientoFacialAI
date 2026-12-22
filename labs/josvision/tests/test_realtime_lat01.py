"""RT-10 / RT-12: validacion servidor de LAT-01, runtime de laboratorio y revision cargada."""
import json
import os
import shutil
import sys
import urllib.error
import urllib.request

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)

from josvision_lab import versioning  # noqa: E402
from josvision_lab.labui.catalog import CARDS, cards_by_gate  # noqa: E402
from josvision_lab.labui.server import LabUiServer  # noqa: E402
from josvision_lab.labui.store import LabError, LabStore, default_state_path  # noqa: E402
from josvision_lab.realtime import (  # noqa: E402
    RuntimeRegistry, RuntimeService, make_physical_calibration, validate_lat01_attempt,
)

def _profile():
    try:
        from josvision_runtime.profiles import get_profile, profile_summary
        return profile_summary(get_profile("GENERAL_REALTIME"))
    except Exception:  # noqa: BLE001
        return {"id": "GENERAL_REALTIME", "version": "general-realtime/1",
                "input_fps_min": 20.0, "perception_fps_min": 20.0,
                "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_age_ms": 300.0,
                "max_gap_ms": 250.0, "min_quality": 0.5, "certifies_realtime": True}


PROFILE = _profile()

CAM = {"source": "rf", "instance": "laboral", "id": "1", "name": "Pasillo"}


def _get(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post(url, obj):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post_error(url, obj):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(url, obj)
    return exc.value.code, json.loads(exc.value.read().decode("utf-8"))["error"]["code"]


def _record(**over):
    revision = over.get("revision", "revL")
    camera = over.get("camera", dict(CAM))
    profile = over.pop("profile", dict(PROFILE))
    metrics_in = over.pop("metrics", None)
    metrics = {"samples": 60, "p50_ms": 45.0, "p95_ms": 80.0, "p99_ms": 110.0,
               "input_fps": 30.0, "analyzed_fps": 28.0, "visual_fps": 28.0,
               "quality": 0.8, "max_age_ms": 150.0, "max_gap_ms": 120.0,
               "identity_mismatches": 0, "expired_used": 0, "profile_satisfied": True,
               "duration_s": 30.0, "presented_frames": 60, "distributed_frames": 60}
    if isinstance(metrics_in, dict):
        metrics.update(metrics_in)
    phys = over.pop("physical_latency", None)
    if phys is None:
        phys = make_physical_calibration(
            camera={k: camera.get(k, "") for k in ("source", "instance", "id")},
            profile=profile, revision=revision, p50_ms=45.0, p95_ms=75.0, p99_ms=90.0,
            samples=60, uncertainty_ms=5.0)
    record = {
        "scope": "rf", "camera": camera, "source_kind": "mjpeg_http", "source_real": True,
        "provider": {"name": "mediapipe-pose-server", "is_real": True},
        "profile": profile, "revision": revision,
        "metrics": metrics,
        "diagnostics": {"confirmed": [], "suspected": []},
        "coverage_state": "OK", "timing_known": True,
        "duration_s": 30.0,
        "physical_latency": phys,
    }
    record.update(over)
    return record


def _store(tmp_path):
    registry = RuntimeRegistry()
    return LabStore(default_state_path(str(tmp_path)), runtime=registry), registry


def _to_gl(store):
    """Deja el laboratorio en GL listo para probar LAT-01 (G1 ya aprobado)."""
    store.gate_ready("G1", revision="rev1", checks=["pytest"])
    for cid in ("PER-01", "PER-02", "PER-03"):
        a = store.record_attempt(cid, outcome="passed", notes="ok")
        store.decide(cid, decision="accepted", note="ok", attempt_id=a["id"])
    store.gate_ready("GL", revision="revL", checks=["pytest"])


# --------------------------------------------------------------------------
# Catalogo y gates (T-RT10-01 .. T-RT10-05, T-RT10-19)
# --------------------------------------------------------------------------

def test_catalog_preserves_43_cards_and_gl_ordering():
    assert len(CARDS) == 43
    ids = [c["id"] for c in CARDS]
    assert len(set(ids)) == 43
    assert len(cards_by_gate("GL")) == 1 and cards_by_gate("GL")[0]["id"] == "LAT-01"
    assert "PER-04" in [c["id"] for c in cards_by_gate("G2")]
    assert "PER-05" in [c["id"] for c in cards_by_gate("G2")]


def test_gl_blocks_g2_and_g1_history_is_preserved(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    snap = store.status({})
    assert snap["current_gate"] == "GL"
    assert {g["id"]: g["status"] for g in snap["gates"]}["G1"] == "accepted"
    # las tres aprobaciones de G1 siguen en el historial
    decided = {d["card_id"] for d in snap["decisions"]}
    assert {"PER-01", "PER-02", "PER-03"} <= decided
    # G2 sigue bloqueado y no se pueden registrar intentos de PER-04/PER-05
    assert all(c["status"] == "bloqueada" for c in snap["cards"] if c["gate"] == "G2")
    for cid in ("PER-04", "PER-05"):
        with pytest.raises(LabError) as exc:
            store.record_attempt(cid, outcome="passed")
        assert exc.value.code == "CARD_BLOCKED"
    # un resultado negativo de LAT-01 se registra pero NO supera GL
    neg = store.record_attempt("LAT-01", outcome="failed", mode="camera", camera=CAM,
                               notes="retraso visible")
    assert neg["validation"]["eligible"] is False
    store.decide("LAT-01", decision="rejected", note="no cumple", attempt_id=neg["id"])
    snap2 = store.status({})
    assert {g["id"]: g["status"] for g in snap2["gates"]}["GL"] == "failed"
    assert all(c["status"] != "planificada" for c in snap2["cards"] if c["gate"] == "G2")
    # con un rechazo global no se puede seguir
    with pytest.raises(LabError) as exc:
        store.record_attempt("PER-04", outcome="passed")
    assert exc.value.code in ("DEVELOPMENT_BLOCKED", "CARD_BLOCKED")


def test_g2_only_opens_after_valid_lat01_acceptance(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    rec = registry.register(_record(revision="revL"))
    attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                                   runtime_session_id=rec["session_id"], notes="ok")
    assert attempt["validation"]["eligible"] is True
    store.decide("LAT-01", decision="accepted", note="ok", attempt_id=attempt["id"])
    snap = store.status({})
    assert snap["current_gate"] == "G2"
    assert {g["id"]: g["status"] for g in snap["gates"]}["GL"] == "accepted"
    # el historial de G1 se conserva
    assert {"PER-01", "PER-02", "PER-03"} <= {d["card_id"] for d in snap["decisions"]}


# --------------------------------------------------------------------------
# Rechazo en servidor (T-RT10-06 .. T-RT10-08, T-RT10-18)
# --------------------------------------------------------------------------

def test_server_rejects_synthetic_evidence_for_lat01(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    with pytest.raises(LabError) as exc:
        store.record_attempt("LAT-01", outcome="passed", mode="synthetic")
    assert exc.value.code == "EVIDENCE_SYNTHETIC"
    with pytest.raises(LabError) as exc2:
        store.record_attempt("LAT-01", outcome="failed", mode="synthetic")
    assert exc2.value.code == "EVIDENCE_SYNTHETIC"
    # sesion marcada como sintetica en el registro del servidor
    rec = registry.register(_record(source_kind="synthetic", source_real=False))
    attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                                   runtime_session_id=rec["session_id"])
    assert attempt["validation"]["eligible"] is False
    assert "session_synthetic" in attempt["validation"]["reasons"]
    with pytest.raises(LabError) as exc3:
        store.decide("LAT-01", decision="accepted", attempt_id=attempt["id"])
    assert exc3.value.code == "ACCEPTANCE_BLOCKED"


def test_server_rejects_lat01_without_sufficient_metrics(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    rec = registry.register(_record(metrics={
        "samples": 3, "p50_ms": 40.0, "p95_ms": 70.0, "analyzed_fps": 28.0,
        "input_fps": 30.0, "identity_mismatches": 0, "expired_used": 0,
        "profile_satisfied": True}))
    attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                                   runtime_session_id=rec["session_id"])
    assert attempt["validation"]["eligible"] is False
    assert "evidence_insufficient" in attempt["validation"]["reasons"]
    with pytest.raises(LabError) as exc:
        store.decide("LAT-01", decision="accepted", attempt_id=attempt["id"])
    assert exc.value.code == "ACCEPTANCE_BLOCKED"
    # el rechazo manual sigue permitido
    store.decide("LAT-01", decision="rejected", note="pocas muestras", attempt_id=attempt["id"])


def test_server_rejects_evidence_from_other_session_revision_or_camera(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    with pytest.raises(LabError) as exc:
        store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                             runtime_session_id="rts-inexistente")
    assert exc.value.code == "RUNTIME_SESSION_UNKNOWN"
    with pytest.raises(LabError) as exc2:
        store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM)
    assert exc2.value.code == "RUNTIME_SESSION_REQUIRED"
    old = registry.register(_record(revision="revVieja"))
    a1 = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                              runtime_session_id=old["session_id"])
    assert "session_revision_mismatch" in a1["validation"]["reasons"]
    other_cam = registry.register(_record(camera={"source": "ojos", "instance": "ojos",
                                                  "id": "9", "name": "Otra"}))
    a2 = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                              runtime_session_id=other_cam["session_id"])
    assert "session_camera_mismatch" in a2["validation"]["reasons"]
    with pytest.raises(LabError) as exc3:
        store.decide("LAT-01", decision="accepted", attempt_id=a2["id"])
    assert exc3.value.code == "ACCEPTANCE_BLOCKED"
    assert "session_camera_mismatch" in exc3.value.message


def test_simulated_provider_and_unknown_timing_prevent_realtime_aptitude(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    for patch, reason in (
        ({"provider": {"name": "simulated-pose", "is_real": False}}, "provider_not_real"),
        # Una calibracion fisica valida cubre source_timing_unknown; para seguir
        # comprobando el rechazo por timing desconocido se quita la calibracion.
        ({"timing_known": False, "physical_latency": {"status": "SIN MEDIR"}},
         "source_timing_unknown"),
        ({"diagnostics": {"confirmed": ["INFERENCE_TOO_SLOW"], "suspected": []}},
         "diagnostics_blocking"),
        ({"coverage_state": "INSUFFICIENT_COVERAGE"}, "coverage_not_ok"),
        ({"metrics": {**_record()["metrics"], "profile_satisfied": False}},
         "profile_not_satisfied"),
        ({"metrics": {**_record()["metrics"], "identity_mismatches": 1}}, "evidence_invalid"),
        ({"physical_latency": {"status": "SIN MEDIR"}}, "physical_latency_not_measured"),
    ):
        rec = registry.register(_record(**patch))
        attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=CAM,
                                       runtime_session_id=rec["session_id"])
        assert reason in attempt["validation"]["reasons"], (patch, attempt["validation"])
        assert attempt["validation"]["eligible"] is False


def test_validation_function_is_deterministic_and_lists_checks():
    out = validate_lat01_attempt(_record(), expected_revision="revL", camera_ref=CAM)
    assert out["eligible"] is True and out["reasons"] == []
    assert set(out["checks"]) >= {"revision", "camera", "source_real", "provider_real",
                                  "evidence_sufficient", "physical_latency"}
    out2 = validate_lat01_attempt(None, expected_revision="x", camera_ref=CAM)
    assert out2["eligible"] is False and out2["reasons"] == ["runtime_session_missing"]


def test_negative_attempt_is_recorded_even_when_engine_is_slow(tmp_path):
    store, registry = _store(tmp_path)
    _to_gl(store)
    rec = registry.register(_record(metrics={"samples": 2, "p50_ms": None, "p95_ms": None,
                                             "analyzed_fps": 1.5, "input_fps": 5.0,
                                             "identity_mismatches": 0, "expired_used": 0,
                                             "profile_satisfied": False}))
    attempt = store.record_attempt("LAT-01", outcome="failed", mode="camera", camera=CAM,
                                   runtime_session_id=rec["session_id"], notes="1.5 FPS")
    assert attempt["outcome"] == "failed"
    assert attempt["validation"]["eligible"] is False
    assert attempt["runtime"]["session_id"] == rec["session_id"]
    # no se puede aprobar un intento negativo
    with pytest.raises(LabError) as exc:
        store.decide("LAT-01", decision="accepted", attempt_id=attempt["id"])
    assert exc.value.code == "ACCEPTANCE_BLOCKED"


# --------------------------------------------------------------------------
# Runtime de laboratorio por HTTP (activacion controlada)
# --------------------------------------------------------------------------

def test_realtime_endpoints_disabled_by_default(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        code, data = _get(srv.url + "/api/realtime/status")
        assert code == 200 and data["realtime"]["enabled"] is False
        code, err = _post_error(srv.url + "/api/realtime/sessions", {
            "camera": CAM, "source": {"kind": "synthetic", "fps": 30}})
        assert code == 409 and err == "REALTIME_DISABLED"
        # /api/status expone la revision cargada al arrancar
        _, st = _get(srv.url + "/api/status")
        assert "loaded" in st["env"] and "loaded_check" in st["env"]
        assert st["env"]["realtime"]["enabled"] is False
    finally:
        srv.stop()


def test_selected_public_snapshot_scrubs_urls_and_secrets():
    from josvision_lab.realtime import _public_snapshot
    out = _public_snapshot({"a": 1, "url": "rtsp://user:pass@host", "x": {"live_url": "/live?token=t",
                                                                          "ok": 2}})
    assert "url" not in out and "live_url" not in out["x"]
    assert out["x"]["ok"] == 2 and out["a"] == 1


def test_realtime_service_rejects_remote_urls():
    with pytest.raises(ValueError):
        RuntimeService._validate_local_url("http://192.168.1.50/cam", allow_loopback=True)
    with pytest.raises(ValueError):
        RuntimeService._validate_local_url("rtsp://127.0.0.1/cam", allow_loopback=True)
    assert RuntimeService._validate_local_url("http://127.0.0.1:8084/live?id=1",
                                              allow_loopback=True).startswith("http://127.0.0.1")


@pytest.mark.skipif(not os.path.isdir(RUNTIME_SRC), reason="josvision-runtime no disponible")
def test_labui_synthetic_session_attempt_is_recorded_ineligible_and_acceptance_blocked(tmp_path):
    from runtime_harness import ServiceHarness
    harness = ServiceHarness(lease_grace_s=0)
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=REPO,
                      realtime_enabled=True, runtime_url=harness.url)
    srv.start()
    try:
        _post(srv.url + "/api/gates/G1/ready", {"revision": "rev1", "checks": ["t"]})
        for cid in ("PER-01", "PER-02", "PER-03"):
            _post(srv.url + f"/api/cards/{cid}/attempts", {"outcome": "passed"})
            _post(srv.url + f"/api/cards/{cid}/decision", {"decision": "accepted"})
        _post(srv.url + "/api/gates/GL/ready", {"revision": "rev1", "checks": ["t"]})
        _, resp = _post(srv.url + "/api/realtime/sessions", {
            "camera": CAM, "source": {"kind": "synthetic", "fps": 30, "diagnostic": True},
            "profile": "DIAGNOSTIC", "provider": "simulated"})
        sid = resp["session"]["session_id"]
        import time
        time.sleep(0.4)
        _, snap = _get(srv.url + f"/api/realtime/sessions/{sid}")
        assert snap["source_real"] is False
        # el intento se registra pero es NO ELEGIBLE; no se puede aprobar
        _, att = _post(srv.url + "/api/cards/LAT-01/attempts", {
            "outcome": "passed", "mode": "camera", "camera": CAM,
            "runtime_session_id": sid})
        validation = att["attempt"]["validation"]
        assert validation["eligible"] is False
        assert "session_synthetic" in validation["reasons"]
        assert "provider_not_real" in validation["reasons"]
        code, err = _post_error(srv.url + "/api/cards/LAT-01/decision", {"decision": "accepted"})
        assert code == 409 and err == "ACCEPTANCE_BLOCKED"
        # la exportacion del snapshot no contiene URLs ni credenciales
        raw = json.dumps(snap)
        assert "token" not in raw and "http://" not in raw
    finally:
        srv.stop()
        harness.stop()


# --------------------------------------------------------------------------
# Revision cargada y proceso obsoleto (RT-12)
# --------------------------------------------------------------------------

def _fake_repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="utf-8")
    for rel in versioning.LAB_FILES:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {rel}\n", encoding="utf-8")
    return root


def test_loaded_revision_detects_stale_process_and_fingerprint_change(tmp_path):
    """T-RT12-01 / T-RT12-02 / T-RT12-03."""
    root = _fake_repo(tmp_path)
    loaded = versioning.capture_loaded(str(root))
    assert loaded["revision"] == "a" * 40
    check = versioning.compare_loaded(loaded, str(root))
    assert check["ok"] is True and check["stale"] is False
    # T-RT12-02: mismo HEAD pero un fichero del componente cambio
    target = root / versioning.LAB_FILES[0]
    target.write_text("# cambiado\n", encoding="utf-8")
    check2 = versioning.compare_loaded(loaded, str(root))
    assert check2["stale"] is True and check2["fingerprint_mismatch"] is True
    assert check2["changed_files"] == [versioning.LAB_FILES[0]]
    # T-RT12-01: el checkout avanza y el codigo del componente cambia; el proceso
    # sigue ejecutando la revision anterior -> desfase detectado.
    (root / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="utf-8")
    target.write_text("# cambiado en la revision nueva\n", encoding="utf-8")
    check3 = versioning.compare_loaded(loaded, str(root))
    assert check3["stale"] is True and check3["revision_mismatch"] is True
    assert versioning.LAB_FILES[0] in check3["changed_files"]
    # Un avance de HEAD que no toca el componente no fuerza reinicio (no hay desfase de codigo).
    fresh = versioning.capture_loaded(str(root))
    (root / ".git" / "refs" / "heads" / "main").write_text("c" * 40 + "\n", encoding="utf-8")
    c = versioning.compare_loaded(fresh, str(root))
    assert c["stale"] is False and c["revision_mismatch"] is True
    # T-RT12-03: sin cambios no hay desfase (no procede reiniciar)
    assert versioning.compare_loaded(fresh, str(root))["stale"] is False


def test_verify_loaded_revision_tool_exit_codes(tmp_path):
    """T-RT12-01/02/04 a traves del verificador usado por el despliegue."""
    import subprocess
    tool = os.path.join(LAB, "tools", "verify_loaded_revision.py")
    root = _fake_repo(tmp_path)
    loaded = versioning.capture_loaded(str(root))
    status = {"env": {"loaded": loaded,
                      "loaded_check": versioning.compare_loaded(loaded, str(root))}}
    f = tmp_path / "status.json"
    f.write_text(json.dumps(status), encoding="utf-8")

    def run(*extra):
        return subprocess.run([sys.executable, tool, *extra], capture_output=True, text=True)

    r0 = run("--status-file", str(f), "--repo-root", str(root))
    assert r0.returncode == 0 and json.loads(r0.stdout)["ok"] is True
    (root / versioning.LAB_FILES[2]).write_text("cambio de codigo", encoding="utf-8")
    r1 = run("--status-file", str(f), "--repo-root", str(root))
    assert r1.returncode == 1 and json.loads(r1.stdout)["reason"] == "fingerprint_mismatch"
    f2 = tmp_path / "sin_marca.json"
    f2.write_text(json.dumps({"env": {}}), encoding="utf-8")
    r3 = run("--status-file", str(f2), "--repo-root", str(root))
    assert r3.returncode == 3
    r2 = run("--url", "http://127.0.0.1:1/rf/lab/api/status", "--timeout", "0.3")
    assert r2.returncode == 2


def test_status_reports_loaded_revision_not_head_per_request(tmp_path):
    root = _fake_repo(tmp_path)
    srv_ctx = {"repo_root": str(root), "out_root": str(tmp_path)}
    from josvision_lab.labui.server import LabApp
    app = LabApp(srv_ctx)
    env = app.env()
    assert env["loaded"]["revision"] == "a" * 40
    assert env["loaded_check"]["ok"] is True
    # el codigo del componente cambia por detras del proceso
    (root / ".git" / "refs" / "heads" / "main").write_text("c" * 40 + "\n", encoding="utf-8")
    (root / versioning.LAB_FILES[1]).write_text("# otra version\n", encoding="utf-8")
    env2 = app.env()
    assert env2["loaded"]["revision"] == "a" * 40       # lo cargado al arrancar
    assert env2["loaded_check"]["stale"] is True        # se detecta el desfase
    assert env2["loaded_check"]["disk_revision"] == "c" * 40
    assert versioning.LAB_FILES[1] in env2["loaded_check"]["changed_files"]
