"""Comando ``josvision_lab lab03-synthetic``: demostraciones sintéticas de LAB03.1–LAB03.3."""
from __future__ import annotations

import json
import math
import os

from .body_motion import BodyMotionAnalyzer
from .freeze import evaluate_freeze_rounds
from .quietness import calibrate_quietness
from .synthetic import TORSO_HEIGHT, make_joints, make_observation

PERIOD_US = 33_333


def run_body_motion_demo() -> dict:
    """Brazo oscilando (oráculo analítico) y traslación coherente (cámara sospechosa)."""
    an = BodyMotionAnalyzer()
    n = 60
    amp = 0.06
    arm_speeds = []
    arm_camera_flags = []
    camera_flags = []
    an2 = BodyMotionAnalyzer()
    for i in range(n):
        t_us = i * PERIOD_US
        t_ms = t_us / 1000.0
        dy = amp * math.sin(2 * math.pi * 2.0 * t_ms / 1000.0)
        # solo brazo derecho se mueve (codo y muñeca)
        off = {"right_elbow": (0.0, dy * 0.5), "right_wrist": (0.0, dy)}
        m = an.feed(make_observation(i, t_us, make_joints(t_ms=t_ms, offsets=off)))
        if m["regions"]["arms"]["usable"]:
            arm_speeds.append(m["regions"]["arms"]["speed_rel_s"])
        if i > 3:
            arm_camera_flags.append(m["camera_motion_suspected"])
        # traslación coherente de todo el cuerpo (cámara empujada) durante los primeros 25 fotogramas
        dx = 0.01 * min(i, 25)
        m2 = an2.feed(make_observation(i, t_us, make_joints(t_ms=t_ms, translate=(dx, 0.0))))
        if 3 < i < 25:
            camera_flags.append(m2["camera_motion_suspected"])
    # oráculo: el centroide de la región de brazos promedia 4 puntos (2 fijos + codo 0.5dy + muñeca dy)
    # => amplitud efectiva 0.375*amp; velocidad pico = 0.375*amp*2π*2 / escala de tronco
    oracle_peak = 0.375 * amp * (2 * math.pi * 2.0) / TORSO_HEIGHT
    return {
        "arm_peak_speed_rel_s_measured": round(max(arm_speeds), 4),
        "arm_peak_speed_rel_s_oracle": round(oracle_peak, 4),
        "arm_speed_within_20pct": abs(max(arm_speeds) - oracle_peak) / oracle_peak < 0.2,
        "arm_only_camera_flag": any(arm_camera_flags),
        "coherent_translation_flagged": bool(camera_flags) and all(camera_flags),
        "regions": sorted(m["regions"].keys()),
    }


def _synthetic_rest_series() -> dict:
    """Velocidades de reposo por región (ruido pequeño); el maniquí no tiene movimiento."""
    out = {}
    for r in ("head", "trunk", "arms", "legs", "feet"):
        out[r] = [round(0.005 + 0.004 * (i % 5), 5) for i in range(100)]
    out["mannequin"] = [0.0] * 100
    return out


def run_quietness_demo() -> dict:
    series = _synthetic_rest_series()
    calib = calibrate_quietness(series, margin_factor=1.5, min_threshold=0.02)
    mannequin_max = max(series["mannequin"])
    threshold = calib["proposed_threshold_rel_s"]
    return {
        "calibration": calib,
        "mannequin_max_speed_rel_s": mannequin_max,
        "mannequin_below_threshold": mannequin_max <= threshold,
        "step_speed_rel_s": 0.5,
        "step_detected_as_motion": 0.5 > threshold,
    }


def run_freeze_demo() -> dict:
    """40 rondas etiquetadas: legales quietas, ilegales con movimiento, ambiguas sin cobertura."""
    threshold = 0.5
    samples = []
    for i in range(40):
        t0 = i * 10_000_000
        moving = (i % 2 == 1)                     # rondas impares con movimiento ilegal
        for k in range(60):
            t = t0 + k * PERIOD_US
            if i >= 36:                           # 4 rondas sin cobertura (señal perdida)
                samples.append((t, None, "unevaluated", "low_coverage"))
            else:
                m = 1.2 if (moving and k >= 20) else 0.05
                samples.append((t, m, "moving" if m > threshold else "quiet", ""))
    rounds = [{"id": i, "start_us": i * 10_000_000 + 1_000_000,
               "end_us": i * 10_000_000 + 1_600_000,
               "truth": "illegal" if i % 2 else "legal"} for i in range(40)]
    res = evaluate_freeze_rounds(rounds, samples, threshold_rel_s=threshold, grace_us=150_000)
    # desfases inyectados: ±100 ms (<= t_err) se evalúan; ±300 ms (> t_err) se abstienen
    offset_rounds = [{"id": 100 + i, "start_us": 1_000_000, "end_us": 1_600_000,
                      "truth": "legal", "offset_us": off}
                     for i, off in enumerate((100_000, -100_000, 300_000, -300_000))]
    offsets = evaluate_freeze_rounds(offset_rounds, samples, threshold_rel_s=threshold,
                                     grace_us=150_000, t_err_us=150_000)
    return {"counts": res["counts"], "offsets": {
        str(r["offset_us"]): r["state"] for r in offsets["rounds"]}}


def collect() -> dict:
    return {"schema": "josvision.lab03.synthetic/1",
            "nivel_evidencia": "demostracion_sintetica",
            "body_motion": run_body_motion_demo(),
            "quietness": run_quietness_demo(),
            "freeze": run_freeze_demo()}


def cmd_lab03_synthetic(args) -> int:
    out = collect()
    if getattr(args, "out_json", None):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0
