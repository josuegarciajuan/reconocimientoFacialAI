"""LAB05: coreografía como datos, forma/amplitud, ritmo y validación por componente (sintético)."""
import json
import os

from josvision import Joint
from josvision_lab.lab05.choreo import beat_period_us, load_choreo, movement_window_us, validate_choreo
from josvision_lab.lab05.commands import collect as lab05_collect, _pose, _choreo_doc
from josvision_lab.lab05.rhythm import (align_series_to_reference, detect_gesture_peaks,
                                        evaluate_rhythm_sync, pulse_times_us, rhythm_lags_us)
from josvision_lab.lab05.shape import compare_movement
from josvision_lab.lab05.validate import evaluate_sequence

HERE = os.path.dirname(os.path.abspath(__file__))
CHOREO_DIR = os.path.join(HERE, "..", "choreo")


def test_choreo_schema_examples_valid_and_invalid_rejected():
    schema = json.load(open(os.path.join(CHOREO_DIR, "schema.json"), encoding="utf-8"))
    assert schema["properties"]["schema"]["const"] == "josvision.choreo/1"
    for name in ("ejemplo-basico.json", "ejemplo-ritmo.json"):
        doc = load_choreo(os.path.join(CHOREO_DIR, name))
        assert doc["schema"] == "josvision.choreo/1"
        w = movement_window_us(doc, doc["movements"][0])
        assert w[0] == 0 and w[1] == int(round(doc["movements"][0]["window_pulses"][1] * beat_period_us(doc["bpm"])))
    # cambiar de coreografía = cambiar solo el archivo (sin tocar código)
    a = load_choreo(os.path.join(CHOREO_DIR, "ejemplo-basico.json"))
    b = load_choreo(os.path.join(CHOREO_DIR, "ejemplo-ritmo.json"))
    assert a["bpm"] != b["bpm"]
    base = _choreo_doc()
    # lado ambiguo
    bad_side = json.loads(json.dumps(base)); bad_side["movements"][0]["side"] = "either"
    assert any("lado" in e for e in validate_choreo(bad_side))
    # articulación inexistente
    bad_joint = json.loads(json.dumps(base)); bad_joint["movements"][0]["joints"] = ["third_arm"]
    assert any("articulación inexistente" in e for e in validate_choreo(bad_joint))
    # ventana solapada
    bad_win = json.loads(json.dumps(base)); bad_win["movements"][1]["window_pulses"] = [3, 7]
    assert any("solapa" in e for e in validate_choreo(bad_win))
    # BPM inválido
    bad_bpm = json.loads(json.dumps(base)); bad_bpm["bpm"] = 0
    assert any("bpm" in e for e in validate_choreo(bad_bpm))


def test_shape_invariant_to_scale_low_on_opposite_side_and_unevaluated_if_hidden():
    move = _choreo_doc()["movements"][0]
    ref = _pose(right_up=True)
    same_scaled = compare_movement(move, ref, _pose(right_up=True, scale=0.75))
    assert same_scaled["shape_score"] > 0.95
    assert abs(same_scaled["amplitude"] - compare_movement(move, ref, ref)["amplitude"]) < 1e-4
    assert same_scaled["amplitude_ok"] is True
    opposite = compare_movement(move, ref, _pose(right_up=False, left_up=True))
    assert opposite["shape_score"] < 0.5
    hidden = compare_movement(move, ref, _pose(right_up=True, hide=("right_wrist",)))
    assert hidden["shape_score"] is None and hidden["amplitude"] is None
    assert any("right_wrist" in u for u in hidden["unevaluated"])
    # amplitud fuera de rango se informa aparte de la forma
    low_amp_move = json.loads(json.dumps(move))
    low_amp_move["amplitude"] = {"min_rel": 5.0, "max_rel": 6.0}
    res = compare_movement(low_amp_move, ref, ref)
    assert res["shape_score"] > 0.95 and res["amplitude_ok"] is False


def test_rhythm_lags_late_gesture_and_uncertain_t_err():
    bpm = 120
    pulses = pulse_times_us(bpm, count=8)
    assert pulses[1] - pulses[0] == 500_000
    on = evaluate_rhythm_sync(pulses, bpm=bpm, t_err_us=0, expected_times_us=pulses)
    assert on["evaluated"] and on["mean_abs_us"] == 0
    late = rhythm_lags_us([t + 300_000 for t in pulses], bpm=bpm, expected_times_us=pulses)
    assert all(lag == 300_000 for lag in late["lags_us"])
    late_eval = evaluate_rhythm_sync([t + 300_000 for t in pulses], bpm=bpm, t_err_us=30_000,
                                     expected_times_us=pulses)
    assert late_eval["evaluated"] and late_eval["mean_us"] == 300_000
    # sin pulsos esperados, el pulso más cercano pliega +300 ms a -200 ms (módulo del periodo)
    wrapped = rhythm_lags_us([t + 300_000 for t in pulses], bpm=bpm)
    assert wrapped["lags_us"][0] == -200_000
    uncertain = evaluate_rhythm_sync(pulses, bpm=bpm, t_err_us=200_000, tolerance_us=150_000)
    assert uncertain["evaluated"] is False and uncertain["reason"] == "timing_uncertain"


def test_rhythm_alignment_recovers_shift_without_erasing_original_error():
    ref_series = [(i * 20_000, 1.0 if 350_000 <= i * 20_000 <= 450_000 else 0.0) for i in range(60)]
    obs_series = [(t + 300_000, v) for t, v in ref_series]
    align = align_series_to_reference(ref_series, obs_series, max_shift_us=500_000, step_us=10_000)
    assert align["shift_us"] == 300_000 and align["residual"] < 0.05
    peaks = detect_gesture_peaks(obs_series, threshold=0.5)
    assert len(peaks) == 1 and 650_000 <= peaks[0][0] <= 750_000


def test_validation_sequence_ambiguous_not_scored_and_unevaluated_visible():
    ann = {f"g{i}": {"shape_ok": True, "amplitude_ok": (i % 2 == 0), "rhythm_ok": True,
                     "ambiguous": i in (7, 8)} for i in range(10)}
    eng = {f"g{i}": {"shape_ok": True, "amplitude_ok": (i % 2 == 0),
                     "rhythm_ok": None if i == 5 else True} for i in range(10)}
    res = evaluate_sequence(eng, ann)
    assert res["gestures"] == 10 and res["scored"] == 8
    assert res["ambiguous"] == ["g7", "g8"]
    assert res["per_component"]["shape"]["evaluated"] == 8
    assert res["per_component"]["shape"]["agreement"] == 1.0
    assert res["per_component"]["amplitude"]["agreement"] == 1.0
    # rhythm: g5 es None => sin evaluar; 7 gestos evaluados, todos acuerdo
    assert res["per_component"]["rhythm"]["evaluated"] == 7
    assert res["unevaluated_ratio"] == 0.2 and res["always_abstains"] is False
    # un sistema que siempre se abstiene se detecta
    all_none = {f"g{i}": {"shape_ok": None, "amplitude_ok": None, "rhythm_ok": None} for i in range(10)}
    res2 = evaluate_sequence(all_none, ann)
    assert res2["always_abstains"] is True and res2["per_component"]["shape"]["agreement"] is None
    # gesto ambiguo marcado por el motor no se puntúa aunque la verdad sea bool
    ann_amb = {"g0": {"shape_ok": True, "amplitude_ok": True, "rhythm_ok": True, "ambiguous": True}}
    res3 = evaluate_sequence({"g0": {"shape_ok": False, "amplitude_ok": False, "rhythm_ok": False}}, ann_amb)
    assert res3["per_component"]["shape"]["evaluated"] == 0


def test_lab05_synthetic_command_values():
    out = lab05_collect()
    assert out["choreo"]["valid"] is True and out["choreo"]["invalid_example_errors"]
    assert out["shape"]["scale_invariant_same"] > 0.95
    assert out["shape"]["opposite_side_shape"] < 0.5
    assert out["shape"]["hidden_shape_score"] is None
    r = out["rhythm"]
    assert r["on_time_mean_abs_us"] == 0 and r["late_300ms_mean_us"] == 300_000
    assert r["uncertain_evaluated"] is False and r["aligned_shift_us"] == 300_000
    v = out["validate"]
    assert v["scored"] == 8 and v["always_abstains"] is False
    assert v["per_component"]["shape"]["agreement"] == 1.0
