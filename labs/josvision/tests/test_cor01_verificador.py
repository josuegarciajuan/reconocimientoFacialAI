"""COR-01: pruebas NEGATIVAS del propio verificador (T-COR01-01..T-COR01-12).

El verificador no puede inventar PASS: si un paso falla o no se ejecuta, la
evidencia debe reflejarlo; si falta un modelo obligatorio, BLOCKED/FAIL; una
evidencia incompleta o incoherente no debe validarse.
"""
import importlib.util
import json
import os
import sys

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)


def _load_verifier():
    path = os.path.join(LAB, "verify_realtime.py")
    spec = importlib.util.spec_from_file_location("verify_realtime_cor", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load_verifier()

FAILED_QUICK = {"lab_tests": {"passed": False, "cmd": "pytest"}, "runtime_tests":
                {"passed": True, "cmd": "pytest"}}
PASSED_QUICK = {"lab_tests": {"passed": True, "cmd": "pytest"},
                "runtime_tests": {"passed": True, "cmd": "pytest"}}


def _emit(tmp_path, results, **kw):
    ev = tmp_path / "ev"
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    V.emit_evidence(str(out), results, evidence_dir=str(ev), **kw)
    return ev


# --- T-COR01-01 / 02 --------------------------------------------------------

def test_rt10_is_fail_when_lab_tests_fail(tmp_path):
    ev = _emit(tmp_path, {"quick": FAILED_QUICK})
    doc = json.load(open(ev / "rt10-labui.json", encoding="utf-8"))
    assert doc["result"] == "FAIL"
    assert doc["metrics"]["lab_tests"]["passed"] is False


def test_unexecuted_step_is_not_run(tmp_path):
    ev = _emit(tmp_path, {})
    for name in ("rt00-baseline.json", "rt06-transport.json", "rt10-labui.json",
                 "rt11-regression.json", "rt04-inference.json"):
        doc = json.load(open(ev / name, encoding="utf-8"))
        assert doc["result"] == "NOT_RUN", (name, doc["result"])
    summary = json.load(open(ev / "realtime-summary.json", encoding="utf-8"))
    assert summary["overall_result"] == "NOT_RUN"
    assert summary["results"] == {}


# --- T-COR01-03: modelo obligatorio ausente ---------------------------------

def test_missing_model_yields_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(V, "VENV_PY", "/nonexistent/python")
    out = V.step_models(str(tmp_path))
    assert out["result"] == "BLOCKED"
    assert out["passed"] is False
    data = json.load(open(tmp_path / "models.json", encoding="utf-8"))
    assert data["result"] == "BLOCKED"


# --- T-COR01-04 / 05: evidencia incompleta o manipulada --------------------

def _valid_doc(name="rt10-labui.json", **over):
    doc = {
        "schema": V.SCHEMA, "date": V.now_iso(), "revision": "a" * 40,
        "fingerprint": "f" * 64, "os": "linux", "python": "3.10",
        "evidence_level": "UNIT_TEST", "result": "PASS",
        "limitations": "limitaciones declaradas", "command": "pytest",
        "metrics": {"tests": {"lab_tests": {"passed": True, "cmd": "pytest"}}},
    }
    doc.update(over)
    return doc


def test_validate_evidence_rejects_incomplete_document(tmp_path):
    (tmp_path / "rt00-baseline.json").write_text(json.dumps(_valid_doc("rt00-baseline.json")),
                                                 encoding="utf-8")
    incomplete = _valid_doc()
    del incomplete["command"]
    (tmp_path / "rt10-labui.json").write_text(json.dumps(incomplete), encoding="utf-8")
    (tmp_path / "realtime-summary.json").write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    out = V.validate_evidence(str(tmp_path))
    assert out["ok"] is False
    assert any("command" in e for e in out["errors"])


def test_validate_evidence_detects_tampered_pass_fixture(tmp_path):
    (tmp_path / "rt00-baseline.json").write_text(json.dumps(_valid_doc("rt00-baseline.json")),
                                                 encoding="utf-8")
    tampered = _valid_doc(metrics={"tests": {"lab_tests": {"passed": False, "cmd": "pytest"}}})
    (tmp_path / "rt10-labui.json").write_text(json.dumps(tampered), encoding="utf-8")
    (tmp_path / "realtime-summary.json").write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    out = V.validate_evidence(str(tmp_path))
    assert out["ok"] is False
    assert any("no superado" in e for e in out["errors"])
    # codigo de salida no satisfactorio del CLI
    code = V.main(["--validate-evidence", "--evidence-dir", str(tmp_path)])
    assert code == 1


def test_validate_evidence_accepts_consistent_pass(tmp_path):
    (tmp_path / "rt00-baseline.json").write_text(json.dumps(_valid_doc("rt00-baseline.json")),
                                                 encoding="utf-8")
    (tmp_path / "rt10-labui.json").write_text(json.dumps(_valid_doc()), encoding="utf-8")
    (tmp_path / "realtime-summary.json").write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    assert V.validate_evidence(str(tmp_path))["ok"] is True


def test_validate_evidence_rejects_pass_with_failed_performance_flag(tmp_path):
    doc = _valid_doc(metrics={"functional": True, "performance_ok": False})
    (tmp_path / "rt00-baseline.json").write_text(json.dumps(_valid_doc("rt00-baseline.json")),
                                                 encoding="utf-8")
    (tmp_path / "rt06-transport.json").write_text(json.dumps(doc), encoding="utf-8")
    (tmp_path / "realtime-summary.json").write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    out = V.validate_evidence(str(tmp_path))
    assert out["ok"] is False
    assert any("performance_ok" in e for e in out["errors"])


# --- T-COR01-06: el estado del gate se refleja del banco --------------------

def test_gate_state_comes_from_bank_not_constant(tmp_path):
    state = tmp_path / "lab-state.json"
    state.write_text(json.dumps({"gates": {"GL": {"status": "waiting_approval"},
                                           "G1": {"status": "accepted"}}}), encoding="utf-8")
    ev1 = _emit(tmp_path / "a", {"quick": PASSED_QUICK}, gate_states_path=str(state))
    d1 = json.load(open(ev1 / "rt10-labui.json", encoding="utf-8"))
    assert d1["metrics"]["gate_states"]["GL"] == "waiting_approval"
    state.write_text(json.dumps({"gates": {"GL": {"status": "accepted"}}}), encoding="utf-8")
    ev2 = _emit(tmp_path / "b", {"quick": PASSED_QUICK}, gate_states_path=str(state))
    d2 = json.load(open(ev2 / "rt10-labui.json", encoding="utf-8"))
    assert d2["metrics"]["gate_states"]["GL"] == "accepted"
    # sin banco, se declara NOT_OBSERVED (no un valor fijo)
    ev3 = _emit(tmp_path / "c", {"quick": PASSED_QUICK})
    d3 = json.load(open(ev3 / "rt10-labui.json", encoding="utf-8"))
    assert d3["metrics"]["gate_states"] == "NOT_OBSERVED"
    assert "lat01_approved" not in d3["metrics"]


# --- T-COR01-07..T-COR01-12: rendimiento vs funcional -----------------------

def test_transport_1fps_functional_but_fails_performance():
    v = V.evaluate_transport_verdict(frames=1, seconds=1.0, analyzed_fps=1.0, p95_ms=40.0,
                                     reconcile_ok=True, connections_after=0)
    assert v["functional"] is True
    assert v["performance"] is False
    assert v["result"] == "FAIL_PERFORMANCE"
    ok = V.evaluate_transport_verdict(frames=300, seconds=10.0, analyzed_fps=28.0,
                                      p95_ms=40.0, reconcile_ok=True, connections_after=0)
    assert ok["passed"] is True


def test_stability_60s_does_not_certify_one_hour():
    v = V.evaluate_stability_verdict(effective_s=60.0, requested_s=60.0, analyzed_fps=28.0,
                                     p95_ms=40.0, rss_known=True, growth_mb=2.0,
                                     reconcile_ok=True)
    assert v["passed"] is True and v["certifies_1h"] is False
    long = V.evaluate_stability_verdict(effective_s=3600.0, requested_s=3600.0,
                                        analyzed_fps=28.0, p95_ms=40.0, rss_known=True,
                                        growth_mb=3.0, reconcile_ok=True)
    assert long["certifies_1h"] is True


def test_stability_unknown_memory_fails():
    v = V.evaluate_stability_verdict(effective_s=60.0, requested_s=60.0, analyzed_fps=28.0,
                                     p95_ms=40.0, rss_known=False, growth_mb=None,
                                     reconcile_ok=True)
    assert v["memory_ok"] is False and v["passed"] is False


def test_source_30fps_with_inference_5fps_fails_profile():
    from josvision_runtime.profiles import evaluate_profile, get_profile
    verdict = evaluate_profile(get_profile("GENERAL_REALTIME"), {
        "input_fps": 30.0, "perception_fps": 5.0, "p95_ms": 90.0, "p99_ms": 120.0,
        "max_age_ms": 200.0, "max_gap_ms": 200.0, "quality": 0.8,
        "capabilities_present": ["body.pose2d"], "identity_mismatches": 0,
        "expired_used": 0, "coverage_state": "OK", "source_timing_known": True,
    })
    assert verdict.satisfied is False
    assert "perception_fps_below_min" in verdict.reasons
    v = V.evaluate_stability_verdict(effective_s=60.0, requested_s=60.0, analyzed_fps=5.0,
                                     p95_ms=40.0, rss_known=True, growth_mb=1.0,
                                     reconcile_ok=True)
    assert v["performance"] is False


def test_simulated_provider_evidence_marked_not_real(tmp_path):
    # el banco nunca acredita IA real con proveedor simulado
    from josvision_runtime import SimulatedPoseProvider
    info = SimulatedPoseProvider().info()
    assert info.is_real is False
    ev = _emit(tmp_path, {"bench": {"passed": True}})
    doc = json.load(open(ev / "rt00-baseline.json", encoding="utf-8"))
    assert doc["metrics"]["provider"]["is_real"] is False
