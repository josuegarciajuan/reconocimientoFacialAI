"""Comando ``josvision_lab lab05-synthetic``: demostraciones sintéticas de LAB05.1–LAB05.4."""
from __future__ import annotations

import json
import os

from josvision import Joint
from .choreo import validate_choreo, beat_period_us
from .rhythm import (align_series_to_reference, detect_gesture_peaks,
                     evaluate_rhythm_sync, pulse_times_us)
from .shape import compare_movement
from .validate import evaluate_sequence


def _choreo_doc():
    return {
        "schema": "josvision.choreo/1", "name": "synthetic-basico", "bpm": 120,
        "beats_per_window": 4,
        "movements": [
            {"id": "der-arriba", "side": "right", "joints": ["right_wrist", "right_elbow"],
             "amplitude": {"min_rel": 0.2, "max_rel": 1.5}, "window_pulses": [0, 4]},
            {"id": "izq-arriba", "side": "left", "joints": ["left_wrist", "left_elbow"],
             "amplitude": {"min_rel": 0.2, "max_rel": 1.5}, "window_pulses": [4, 8]},
        ],
    }


def _pose(scale=1.0, right_up=True, left_up=False, hide=()):
    base = {"nose": (0.5, 0.1), "left_shoulder": (0.65, 0.30), "right_shoulder": (0.35, 0.30),
            "left_hip": (0.60, 0.62), "right_hip": (0.40, 0.62),
            "left_elbow": (0.67, 0.42), "right_elbow": (0.33, 0.42),
            "left_wrist": (0.68, 0.54), "right_wrist": (0.32, 0.54)}
    if right_up:
        base["right_elbow"] = (0.33, 0.22); base["right_wrist"] = (0.32, 0.12)
    if left_up:
        base["left_elbow"] = (0.67, 0.22); base["left_wrist"] = (0.68, 0.12)
    out = {}
    for n, (x, y) in base.items():
        x = 0.5 + (x - 0.5) * scale
        y = 0.5 + (y - 0.5) * scale
        if n in hide:
            out[n] = Joint(None, None, False, 0.0)
        else:
            out[n] = Joint(round(x, 6), round(y, 6), True, 0.9)
    return out


def run_choreo_demo() -> dict:
    doc = _choreo_doc()
    errs = validate_choreo(doc)
    bad = json.loads(json.dumps(doc))
    bad["movements"][0]["joints"] = ["right_wrist", "third_arm"]
    return {"valid": not errs, "errors": errs, "invalid_example_errors": validate_choreo(bad),
            "beat_period_us": beat_period_us(doc["bpm"])}


def run_shape_demo() -> dict:
    move = _choreo_doc()["movements"][0]
    ref = _pose(right_up=True)
    same = compare_movement(move, ref, _pose(right_up=True, scale=0.8))
    opposite = compare_movement(move, ref, _pose(right_up=False, left_up=True))
    hidden = compare_movement(move, ref, _pose(right_up=True, hide=("right_wrist",)))
    return {"scale_invariant_same": same["shape_score"],
            "scale_invariant_amplitude": same["amplitude"],
            "opposite_side_shape": opposite["shape_score"],
            "hidden_unevaluated": hidden["unevaluated"],
            "hidden_shape_score": hidden["shape_score"]}


def run_rhythm_demo() -> dict:
    bpm = 120
    pulses = pulse_times_us(bpm, count=8)
    on_time = evaluate_rhythm_sync(pulses, bpm=bpm, t_err_us=0, expected_times_us=pulses)
    late = evaluate_rhythm_sync([t + 300_000 for t in pulses], bpm=bpm, t_err_us=30_000,
                                expected_times_us=pulses)
    uncertain = evaluate_rhythm_sync([t + 300_000 for t in pulses], bpm=bpm, t_err_us=200_000,
                                     tolerance_us=150_000, expected_times_us=pulses)
    # forma con gesto retrasado: la alineación encuentra +300 ms sin cambiar el desfase original
    ref_series = [(i * 20_000, 1.0 if 350_000 <= i * 20_000 <= 450_000 else 0.0) for i in range(60)]
    obs_series = [(t + 300_000, v) for t, v in ref_series]
    align = align_series_to_reference(ref_series, obs_series, max_shift_us=500_000, step_us=10_000)
    peaks = detect_gesture_peaks(obs_series, threshold=0.5)
    return {"on_time_mean_abs_us": on_time["mean_abs_us"],
            "late_300ms_mean_us": late["mean_us"],
            "uncertain_evaluated": uncertain["evaluated"],
            "uncertain_reason": uncertain.get("reason"),
            "aligned_shift_us": align["shift_us"], "aligned_residual": align["residual"],
            "late_peak_detected": len(peaks) >= 1}


def run_validate_demo() -> dict:
    ann = {f"g{i}": {"shape_ok": True, "amplitude_ok": (i % 2 == 0), "rhythm_ok": True,
                     "ambiguous": i in (7, 8)} for i in range(10)}
    eng = {f"g{i}": {"shape_ok": True, "amplitude_ok": (i % 2 == 0), "rhythm_ok": None if i == 5 else True}
           for i in range(10)}
    return evaluate_sequence(eng, ann)


def collect() -> dict:
    return {"schema": "josvision.lab05.synthetic/1",
            "nivel_evidencia": "demostracion_sintetica",
            "choreo": run_choreo_demo(), "shape": run_shape_demo(),
            "rhythm": run_rhythm_demo(), "validate": run_validate_demo()}


def cmd_lab05_synthetic(args) -> int:
    out = collect()
    if getattr(args, "out_json", None):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0
