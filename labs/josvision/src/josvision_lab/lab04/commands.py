"""Comando ``josvision_lab lab04-synthetic``: demostraciones sintéticas de LAB04.1–LAB04.4."""
from __future__ import annotations

import json
import os


def run_tracking_demo() -> dict:
    from .tracking import TwoLaneTracker
    tr = TwoLaneTracker(aspect=1.0, max_jump=0.18, ambiguity_margin=0.04)
    # dos jugadores en sus carriles (avance leve sin acercarse a la ambigüedad)
    for i in range(30):
        t = i * 33_333
        xa = 0.30 + 0.002 * i
        xb = 0.70 - 0.002 * i
        tr.step(t, [(xa, 0.75), (xb, 0.75)])
    clean = tr.metrics()
    # oclusión total breve y reaparición cerca -> recuperación
    tr2 = TwoLaneTracker()
    for i in range(10):
        tr2.step(i * 33_333, [(0.30, 0.75), (0.70, 0.75)])
    for i in range(10, 14):
        tr2.step(i * 33_333, [(0.30, 0.75)])          # el segundo desaparece
    for i in range(14, 20):
        tr2.step(i * 33_333, [(0.30, 0.75), (0.70, 0.75)])
    recovered = tr2.metrics()
    # cruce con ambigüedad (detecciones casi coincidentes) => pistas separadas con aviso
    tr3 = TwoLaneTracker()
    for i in range(6):
        tr3.step(i * 33_333, [(0.49, 0.75), (0.51, 0.75)])
    amb = tr3.metrics()
    return {"clean_two_lanes": clean, "recovered_after_occlusion": recovered,
            "ambiguous_crossing": amb}


def run_floor_demo() -> dict:
    from .floor import calibrate_floor, project, validate_floor
    # mundo en cm, suelo a escala 100 px = 100 cm (homografía afín exacta por construcción)
    world_cal = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    img_cal = [(200.0, 400.0), (400.0, 400.0), (400.0, 200.0), (200.0, 200.0)]
    calib = calibrate_floor(img_cal, world_cal, ref_threshold_px=8.0)
    world_val = [(50.0, 50.0), (25.0, 75.0), (75.0, 25.0), (10.0, 90.0)]
    # imagen conocida por construcción (2 px/cm): x_img = 200 + 2*u, y_img = 400 - 2*v
    img_val = [(200.0 + 2.0 * u, 400.0 - 2.0 * v) for u, v in world_val]
    err = validate_floor(calib, img_val, world_val)
    # cámara movida 5 cm = 10 px con 2 px/cm
    moved = calib.check_references([(x + 10.0, y) for x, y in calib.reference_points])
    return {"homography": [round(v, 6) for v in calib.H],
            "validation": {k: (None if v is None else round(v, 6)) for k, v in err.items()},
            "camera_moved_5cm_detected": (not moved) and calib.status == "invalidated",
            "reason": calib.reason}


def run_sync_demo() -> dict:
    from .sync import estimate_audio_delay, evaluate_synced_wall
    pairs = [(1_000_000 + i * 100_000, 1_000_000 + i * 100_000 + 60_000 + (i % 3) * 1_000)
             for i in range(50)]
    est = estimate_audio_delay(pairs)
    cases = []
    for move_ms, recv_ms, label in ((50, 350, "touches_limit"), (200, 380, "penalizable"),
                                    (0, 300, "at_signal")):
        v = evaluate_synced_wall(move_video_us=1_000_000 + move_ms * 1000,
                                 recv_video_us=1_000_000 + recv_ms * 1000,
                                 signal_audio_us=1_000_000, delay_us=est["median_us"],
                                 t_err_us=max(30_000, est["t_err_us"]))
        cases.append({"label": label, "verdict": v["verdict"], "reason": v["reason"]})
    # audio desfasado a propósito 200 ms: compensar mal (delay_us=0) sanciona un movimiento legal
    bad = evaluate_synced_wall(move_video_us=1_000_000 + 310_000,
                               recv_video_us=1_000_000 + 390_000,
                               signal_audio_us=1_000_000, delay_us=0, t_err_us=30_000)
    good = evaluate_synced_wall(move_video_us=1_000_000 + 310_000,
                                recv_video_us=1_000_000 + 390_000,
                                signal_audio_us=1_000_000, delay_us=200_000, t_err_us=30_000)
    return {"audio_delay": est, "cases": cases,
            "desfase_200ms_verdict": bad["verdict"], "desfase_200ms_corrected_verdict": good["verdict"]}


def run_rounds_demo() -> dict:
    from .rounds import evaluate_pared_rounds
    period = 33_333
    rounds = []
    for rid in range(30):
        legal = rid % 2 == 0
        samples = []
        for k in range(40):
            t = k * period
            # tras la pared (a los 0.3 s) el ilegal sigue moviéndose después de la reacción
            moving = (not legal) and k >= 18
            samples.append((t, 1.0 if moving else 0.05))
        rounds.append({"id": rid, "truth": "legal" if legal else "illegal",
                       "go_start_us": 0, "wall_us": 300_000,
                       "players": {"p1": {"samples": samples}}})
    res = evaluate_pared_rounds(rounds, stop_threshold_rel_s=0.5, reaction_us=150_000)
    # ronda con tiempos ambiguos => sin decisión
    amb = evaluate_pared_rounds([{"id": "amb", "truth": "legal", "wall_us": 300_000,
                                  "t_err_us": 400_000,
                                  "players": {"p1": {"samples": rounds[0]["players"]["p1"]["samples"]}}}],
                                tolerance_err_us=150_000)
    return {"counts": res["counts"], "ambiguous_round": amb["counts"]}


def collect() -> dict:
    return {"schema": "josvision.lab04.synthetic/1",
            "nivel_evidencia": "demostracion_sintetica",
            "tracking": run_tracking_demo(),
            "floor": run_floor_demo(),
            "sync": run_sync_demo(),
            "rounds": run_rounds_demo()}


def cmd_lab04_synthetic(args) -> int:
    out = collect()
    if getattr(args, "out_json", None):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0
