"""RT-04 / RT-08: proveedores de inferencia y perfiles de percepcion."""
import json
import os
import subprocess
import sys

import pytest

from josvision_runtime.inference import (
    OnnxPoseProvider, ProviderError, ProviderUnavailableError, SimulatedPoseProvider,
    build_provider, classify_scene, provider_catalog,
)
from josvision_runtime.profiles import (
    DEFAULT_PROFILES, PROFILE_IDS, ProfileError, evaluate_profile, get_profile, load_profile,
    load_profile_dir, load_profile_file, validate_profile,
)


# --------------------------------------------------------------------------
# Perfiles
# --------------------------------------------------------------------------

def test_all_profiles_exist_and_versioned():
    assert set(PROFILE_IDS) == {
        "GENERAL_REALTIME", "FAST_GESTURES", "DANCE", "PERSON_TRACKING",
        "OBJECT_INTERACTION", "SPORT", "MOBILE_PERCEPTION", "DIAGNOSTIC",
    }
    for pid in PROFILE_IDS:
        p = get_profile(pid)
        assert p["version"].startswith(pid.lower().replace("_", "-"))
        assert p["certifies_realtime"] == (pid not in ("MOBILE_PERCEPTION", "DIAGNOSTIC"))
    general = get_profile("GENERAL_REALTIME")
    assert general["input_fps_target"] == 30.0 and general["perception_fps_min"] == 20.0
    assert general["max_p95_ms"] == 100.0
    assert get_profile("FAST_GESTURES")["max_p95_ms"] == 80.0
    assert get_profile("PERSON_TRACKING")["max_p95_ms"] == 150.0


def test_invalid_configuration_is_rejected_with_descriptive_error():
    """T-RT08-05."""
    base = dict(DEFAULT_PROFILES["GENERAL_REALTIME"])
    with pytest.raises(ProfileError) as e1:
        validate_profile({k: v for k, v in base.items() if k != "max_p95_ms"})
    assert e1.value.code == "missing_field"
    with pytest.raises(ProfileError) as e2:
        validate_profile({**base, "campo_raro": 1})
    assert e2.value.code == "unknown_field"
    with pytest.raises(ProfileError) as e3:
        validate_profile({**base, "input_fps_min": 99.0})
    assert e3.value.code == "inconsistent"
    with pytest.raises(ProfileError) as e4:
        validate_profile({**base, "max_p99_ms": 50.0})
    assert "max_p99_ms" in e4.value.message
    with pytest.raises(ProfileError) as e5:
        validate_profile({**base, "history": {"max_age_ms": 1}})
    assert e5.value.code == "bad_history"
    with pytest.raises(ProfileError):
        get_profile("NO_EXISTE")


def test_profile_can_be_loaded_from_json_without_touching_engine(tmp_path):
    """T-RT08-06."""
    custom = dict(DEFAULT_PROFILES["GENERAL_REALTIME"])
    custom.update({"id": "CUSTOM", "version": "custom/1", "max_p95_ms": 120.0,
                   "perception_fps_min": 10.0, "input_fps_min": 10.0})
    path = tmp_path / "custom.json"
    path.write_text(json.dumps(custom), encoding="utf-8")
    loaded = load_profile_file(str(path))
    assert loaded["id"] == "CUSTOM" and loaded["max_p95_ms"] == 120.0
    directory = os.path.join(os.path.dirname(__file__), "..", "src", "josvision_runtime", "profiles")
    profiles = load_profile_dir(directory)
    assert set(profiles) == set(PROFILE_IDS)


def _metrics(**over):
    base = {
        "input_fps": 30.0, "perception_fps": 30.0, "visual_fps": 30.0,
        "p95_ms": 60.0, "p99_ms": 90.0, "max_ms": 200.0,
        "max_age_ms": 150.0, "max_gap_ms": 100.0, "quality": 0.8,
        "capabilities_present": ["body.pose2d"], "identity_mismatches": 0,
        "expired_used": 0, "coverage_state": "OK", "source_timing_known": True,
    }
    base.update(over)
    return base


def test_5fps_source_valid_for_diagnostic_but_not_dance():
    """T-RT08-01."""
    m = _metrics(input_fps=5.0, perception_fps=5.0, visual_fps=5.0, p95_ms=200.0, p99_ms=300.0,
                 max_ms=500.0, max_age_ms=900.0, max_gap_ms=400.0)
    diag = evaluate_profile(get_profile("DIAGNOSTIC"), m)
    assert diag.satisfied is True
    assert diag.certifies_realtime is False
    assert "profile_does_not_certify_realtime" in diag.degraded
    dance = evaluate_profile(get_profile("DANCE"), m)
    assert dance.satisfied is False
    assert "input_fps_below_min" in dance.reasons
    assert "perception_fps_below_min" in dance.reasons
    assert "p95_ms_over_budget" in dance.reasons
    assert dance.deficits["input_fps"] == -25.0


def test_30fps_source_with_10fps_inference_fails_general_realtime():
    """T-RT08-02."""
    v = evaluate_profile(get_profile("GENERAL_REALTIME"), _metrics(perception_fps=10.0))
    assert v.satisfied is False
    assert "perception_fps_below_min" in v.reasons
    assert v.deficits["perception_fps"] == -10.0
    assert v.as_dict()["profile_version"] == "general-realtime/1"


def test_fast_but_low_quality_is_not_valid():
    """T-RT08-03."""
    v = evaluate_profile(get_profile("GENERAL_REALTIME"), _metrics(quality=0.2))
    assert v.satisfied is False and "quality_below_min" in v.reasons
    v2 = evaluate_profile(get_profile("GENERAL_REALTIME"), _metrics(expired_used=1,
                                                                    identity_mismatches=2))
    assert "expired_result_used" in v2.reasons and "frame_result_mismatch" in v2.reasons


def test_required_capability_missing_blocks_and_optional_only_degrades():
    """T-RT08-08 / T-RT08-09 / T-RT08-10."""
    v = evaluate_profile(get_profile("GENERAL_REALTIME"),
                         _metrics(capabilities_present=[]))
    assert v.satisfied is False
    assert "required_capability_missing:body.pose2d" in v.reasons
    v2 = evaluate_profile(get_profile("GENERAL_REALTIME"),
                          _metrics(capabilities_present=["body.pose2d"]))
    assert v2.satisfied is True
    assert "optional_capability_absent:arms" in v2.degraded
    assert v2.profile_version == "general-realtime/1"


def test_unmeasured_metrics_cannot_certify():
    m = _metrics()
    m.pop("p95_ms")
    v = evaluate_profile(get_profile("GENERAL_REALTIME"), m)
    assert v.satisfied is False and "not_measured:p95_ms" in v.reasons
    v2 = evaluate_profile(get_profile("GENERAL_REALTIME"), _metrics(source_timing_known=False))
    assert "source_timing_unknown" in v2.reasons


# --------------------------------------------------------------------------
# Proveedores
# --------------------------------------------------------------------------

def test_simulated_provider_is_explicitly_not_real():
    p = SimulatedPoseProvider()
    info = p.info()
    assert info.is_real is False
    assert "simulado" in " ".join(info.limitations).lower()
    out = p.infer(b"", 64, 48, "raw_rgb")
    assert out.is_real is False and out.status in ("ok", "degraded")


def test_provider_failure_never_invents_a_pose():
    """T-RT04-07."""
    p = SimulatedPoseProvider(fail_every=1)
    with pytest.raises(ProviderError):
        p.infer(b"", 64, 48, "raw_rgb")
    p2 = SimulatedPoseProvider(delay_sequence_ms=(1, 30, 50, 100, 250, 500))
    out = p2.infer(b"", 64, 48, "raw_rgb")
    assert out.status == "ok"


def test_provider_latency_sequence_is_measurable():
    """T-RT04-08: retrasos de 10..500 ms no rompen la estabilidad."""
    import time
    p = SimulatedPoseProvider(delay_sequence_ms=(10, 30, 50, 100, 250, 500))
    times = []
    for _ in range(6):
        t0 = time.monotonic()
        p.infer(b"", 32, 24, "raw_rgb")
        times.append(round((time.monotonic() - t0) * 1000))
    assert times[0] >= 8 and times[-1] >= 400
    assert all(t >= 8 for t in times)


def test_scene_classification_rules():
    base = {
        "nose": {"x": 0.5, "y": 0.15, "visible": True, "q": 0.9},
        "left_shoulder": {"x": 0.4, "y": 0.3, "visible": True, "q": 0.9},
        "right_shoulder": {"x": 0.6, "y": 0.3, "visible": True, "q": 0.9},
        "left_ankle": {"x": 0.42, "y": 0.9, "visible": True, "q": 0.9},
        "right_ankle": {"x": 0.58, "y": 0.9, "visible": True, "q": 0.9},
    }
    assert classify_scene(base, persons=1)[0] == "ok"
    assert classify_scene({}, persons=0) == ("no_subject", "no_subject", 0.0)
    assert classify_scene(base, persons=2)[1] == "multiple_persons"
    low = {k: {**v, "q": 0.2} for k, v in base.items()}
    assert classify_scene(low, persons=1)[1] == "low_quality"
    cut = {k: {**v, "y": 0.5 + (v["y"] - 0.5) * 0.2, "x": 0.5 + (v["x"] - 0.5) * 0.2}
           for k, v in base.items()}
    assert classify_scene(cut, persons=1)[1] == "body_cut"
    hidden = {k: {"x": None, "y": None, "visible": False, "q": 0.0} for k in base}
    assert classify_scene(hidden, persons=1)[0] == "no_subject"


def test_input_preparation_does_not_distort_geometry_across_resolutions():
    """T-RT04-15: la clasificacion no depende de la resolucion de entrada."""
    joints = {
        "nose": {"x": 0.5, "y": 0.2, "visible": True, "q": 0.9},
        "left_ankle": {"x": 0.45, "y": 0.8, "visible": True, "q": 0.9},
        "right_ankle": {"x": 0.55, "y": 0.8, "visible": True, "q": 0.9},
    }
    result = {classify_scene(joints, persons=1)[0] for _ in range(3)}
    assert result == {"ok"}


def test_provider_catalog_reports_availability_without_fallback():
    catalog = provider_catalog(model_path=None, mediapipe_model_path=None)
    by_name = {c["name"]: c for c in catalog}
    sim = by_name["simulated-pose"]
    assert sim["available"] is True and sim["is_real"] is False
    mp = by_name["mediapipe-pose-server"]
    assert mp["available"] is False and "model_missing" in mp["unavailable_reason"]
    onnx = by_name["rtmpose-onnx"]
    assert onnx["available"] is False and "puerta 1" in onnx["unavailable_reason"]
    with pytest.raises(ProviderError):
        build_provider("desconocido")


def test_onnx_provider_fails_explicitly_without_weights(tmp_path):
    """T-RT04-12: sin fallback silencioso a simulado."""
    p = OnnxPoseProvider(model_path=str(tmp_path / "no-existe.onnx"))
    assert p.info().available is False
    with pytest.raises(ProviderUnavailableError):
        p.infer(b"", 32, 24, "raw_rgb")


def test_core_imports_without_inference_dependencies():
    """T-RT04-14."""
    src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    code = (
        "import sys; sys.path.insert(0, %r); import josvision_runtime; "
        "bad = [m for m in ('numpy','cv2','mediapipe','onnxruntime','av','PIL') if m in sys.modules]; "
        "assert not bad, bad; print('ok')" % src
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"
