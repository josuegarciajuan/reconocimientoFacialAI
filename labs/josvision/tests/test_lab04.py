"""LAB04: carriles, calibración del suelo, sincronía audible y rondas 1,2,3,pared (sintético)."""
from josvision import Session, SessionConfig, VirtualClock
from josvision_lab.lab04.commands import collect as lab04_collect
from josvision_lab.lab04.floor import (FloorCalibration, calibrate_floor, ground_points,
                                       project, validate_floor)
from josvision_lab.lab04.rounds import (ParedRoundConsumer, evaluate_pared_round,
                                        evaluate_pared_rounds)
from josvision_lab.lab04.sync import (estimate_audio_delay, evaluate_synced_wall,
                                      signal_in_video_clock)
from josvision_lab.lab04.tracking import TwoLaneTracker
from josvision_lab.lab03.synthetic import make_joints, make_observation

PERIOD = 33_333


def test_tracking_two_lanes_no_fragments_and_lane_change_recorded():
    tr = TwoLaneTracker(aspect=1.0, max_jump=0.18, ambiguity_margin=0.04)
    for i in range(30):
        tr.step(i * PERIOD, [(0.30 + 0.002 * i, 0.75), (0.70 - 0.002 * i, 0.75)])
    m = tr.metrics()
    assert m["tracks"] == 2 and m["fragments"] == 0 and m["lane_changes"] == 0
    # un jugador cruza de carril claramente (lejos del otro)
    tr2 = TwoLaneTracker(aspect=1.0, max_jump=0.18, ambiguity_margin=0.04)
    for i in range(40):
        tr2.step(i * PERIOD, [(0.20 + 0.015 * i, 0.75), (0.90, 0.75)])
    assert tr2.metrics()["lane_changes"] >= 1 and tr2.metrics()["tracks"] == 2


def test_tracking_ambiguity_never_merges_and_occlusion_recovers():
    tr = TwoLaneTracker(ambiguity_margin=0.04)
    for i in range(4):
        out = tr.step(i * PERIOD, [(0.49, 0.75), (0.51, 0.75)])
    assert out["ambiguous"] and tr.metrics()["ambiguous"] >= 1
    # oclusión breve y reaparición cerca => misma pista recuperada
    tr2 = TwoLaneTracker(max_jump=0.18, max_missing_us=1_000_000)
    for i in range(5):
        tr2.step(i * PERIOD, [(0.30, 0.75), (0.70, 0.75)])
    for i in range(5, 9):
        tr2.step(i * PERIOD, [(0.30, 0.75)])
    recovered_ids = []
    for i in range(9, 14):
        out2 = tr2.step(i * PERIOD, [(0.30, 0.75), (0.70, 0.75)])
        recovered_ids += [r["track_id"] for r in out2["recovered"]]
    assert tr2.metrics()["tracks"] == 2 and tr2.metrics()["recovered"] >= 1
    assert "t2" in recovered_ids


def test_floor_homography_validation_camera_moved_and_feet_only():
    world_cal = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    img_cal = [(200.0, 400.0), (400.0, 400.0), (400.0, 200.0), (200.0, 200.0)]
    calib = calibrate_floor(img_cal, world_cal, ref_threshold_px=8.0)
    assert calib is not None and calib.status == "valid"
    assert project(calib.H, (300.0, 300.0)) == (50.0, 50.0)
    val_w = [(50.0, 50.0), (25.0, 75.0), (75.0, 25.0), (10.0, 90.0)]
    val_i = [(200.0 + 2.0 * u, 400.0 - 2.0 * v) for u, v in val_w]
    err = validate_floor(calib, val_i, val_w)
    assert err["max"] < 1e-6 and err["n"] == 4
    # cámara movida 5 cm (10 px con 2 px/cm) supera el umbral de 8 px => invalidada
    assert calib.check_references([(x + 10.0, y) for x, y in calib.reference_points]) is False
    assert calib.status == "invalidated" and "camera_moved" in calib.reason
    assert calib.project_feet((300.0, 300.0)) is None
    # mano elevada no es apoyo de pies; tobillos sí
    obs = make_observation(0, 0, make_joints(offsets={"right_wrist": (0.0, -0.4)}))
    feet = ground_points(obs)
    assert set(feet) == {"left_ankle", "right_ankle"}
    hidden = make_observation(0, 0, make_joints(hidden=("left_ankle",)))
    assert set(ground_points(hidden)) == {"right_ankle"}


def test_audio_sync_delay_and_wall_cases_with_deliberate_offset():
    pairs = [(1_000_000 + i * 100_000, 1_000_000 + i * 100_000 + 60_000 + (i % 3) * 1_000)
             for i in range(50)]
    est = estimate_audio_delay(pairs)
    assert est["usable"] and est["median_us"] == 61_000 and est["t_err_us"] >= 0
    assert signal_in_video_clock(100, 60_000) == 60_100
    # casos del contrato LAB00 (reacción 150 ms, error 30 ms)
    base = 1_000_000
    v = evaluate_synced_wall(move_video_us=base - 50_000, recv_video_us=base + 210_000,
                             signal_audio_us=base, delay_us=0, t_err_us=30_000)
    assert v["verdict"] == "no_penalty" and v["reason"] == "before_signal"
    v2 = evaluate_synced_wall(move_video_us=base + 150_000, recv_video_us=base + 230_000,
                              signal_audio_us=base, delay_us=0, t_err_us=30_000)
    assert v2["verdict"] == "no_penalty" and v2["reason"] == "interval_touches_limit"
    v3 = evaluate_synced_wall(move_video_us=base + 310_000, recv_video_us=base + 390_000,
                              signal_audio_us=base, delay_us=0, t_err_us=30_000)
    assert v3["verdict"] == "penalizable"
    v4 = evaluate_synced_wall(move_video_us=base + 310_000, recv_video_us=base + 660_000,
                              signal_audio_us=base, delay_us=0, t_err_us=30_000)
    assert v4["verdict"] == "unevaluated" and v4["reason"] == "expired"
    # audio desfasado a propósito 200 ms: sin compensar se sanciona un movimiento legal;
    # con la compensación correcta (delay_us=200 ms) queda en el límite y no se sanciona
    bad = evaluate_synced_wall(move_video_us=base + 310_000, recv_video_us=base + 390_000,
                               signal_audio_us=base, delay_us=0, t_err_us=30_000)
    assert bad["verdict"] == "penalizable"
    good = evaluate_synced_wall(move_video_us=base + 310_000, recv_video_us=base + 390_000,
                                signal_audio_us=base, delay_us=200_000, t_err_us=30_000)
    assert good["verdict"] == "no_penalty"
    noclock = evaluate_synced_wall(move_video_us=base, recv_video_us=base + 100_000,
                                   signal_audio_us=base, delay_us=0, t_err_us=30_000,
                                   clocks_comparable=False)
    assert noclock["verdict"] == "unevaluated"


def test_pared_rounds_legal_illegal_ambiguous_and_no_always_abstain():
    samples = [(k * PERIOD, 1.0 if k >= 18 else 0.05) for k in range(40)]
    clean_samples = [(k * PERIOD, 0.05) for k in range(40)]
    assert evaluate_pared_round(clean_samples, wall_us=300_000)["state"] == "clean"
    d = evaluate_pared_round(samples, wall_us=300_000)
    assert d["state"] == "infraction" and d["first_motion_us"] >= 450_000
    # desfase mayor que la tolerancia => sin decisión
    assert evaluate_pared_round(clean_samples, wall_us=300_000,
                                t_err_us=400_000, tolerance_err_us=150_000)["reason"] == "timing_uncertain"
    # sin cobertura => sin decisión
    no_cov = [(k * PERIOD, None) for k in range(40)]
    assert evaluate_pared_round(no_cov, wall_us=300_000)["reason"] == "low_coverage"
    rounds = [
        {"id": 0, "truth": "legal", "wall_us": 300_000, "players": {"p": {"samples": clean_samples}}},
        {"id": 1, "truth": "illegal", "wall_us": 300_000, "players": {"p": {"samples": samples}}},
        {"id": 2, "truth": "legal", "wall_us": 300_000, "t_err_us": 500_000,
         "players": {"p": {"samples": clean_samples}}},
    ]
    agg = evaluate_pared_rounds(rounds, stop_threshold_rel_s=0.5, tolerance_err_us=150_000)
    c = agg["counts"]
    assert c["false_sanctions"] == 0 and c["omissions"] == 0
    assert c["clean"] == 1 and c["infraction"] == 1 and c["no_decision"] == 1
    assert c["no_decision_ratio"] == round(1 / 3, 4)
    # posiciones: avance y error de meta
    pos = [(k * PERIOD, 0.01 * k) for k in range(15)]
    dm = evaluate_pared_round(clean_samples, wall_us=300_000, go_start_us=0, positions=pos, goal_m=2.0)
    assert dm["advance_m"] > 0 and "goal_error_cm" in dm


def test_pared_consumer_measures_motion_and_evaluates_signal():
    cons = ParedRoundConsumer(stop_threshold_rel_s=0.5)
    session = Session(SessionConfig(session_id="lab04", profile="lab.minimal",
                                    capabilities=("observations",)),
                      VirtualClock("virtual:main"))
    assert session.add_consumer(cons).available
    for i in range(40):
        t = i * PERIOD
        # cuerpo quieto (respiración mínima) hasta la pared; luego nada
        session.ingest(make_observation(i, t, make_joints(noise=0.001), track_id="p1"))
    session.close("end_of_stream")
    key = next(iter(cons.series))
    cons.signals[key] = {"go": 0, "wall": 300_000}
    assert cons.evaluate_track(key)["state"] in ("clean", "no_decision")
    assert cons.result()["tracks"] == 1


def test_lab04_synthetic_command_values():
    out = lab04_collect()
    t = out["tracking"]
    assert t["clean_two_lanes"]["tracks"] >= 2 and t["clean_two_lanes"]["fragments"] == 0
    assert t["recovered_after_occlusion"]["recovered"] >= 1
    assert t["ambiguous_crossing"]["ambiguous"] >= 1
    f = out["floor"]
    assert f["camera_moved_5cm_detected"] is True
    assert f["validation"]["max"] < 1e-6
    s = out["sync"]
    assert s["audio_delay"]["usable"] is True
    assert s["desfase_200ms_verdict"] == "penalizable"
    assert s["desfase_200ms_corrected_verdict"] == "no_penalty"
    r = out["rounds"]["counts"]
    assert r["false_sanctions"] == 0 and r["omissions"] == 0 and r["no_decision"] == 0
    assert out["rounds"]["ambiguous_round"]["no_decision"] == 1
