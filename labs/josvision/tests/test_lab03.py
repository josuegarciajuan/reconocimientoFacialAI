"""LAB03: movimiento corporal relativo, calibración de quietud y rondas Dance Freeze (sintético)."""
import math

from josvision import Session, SessionConfig, VirtualClock
from josvision_lab.lab03.body_motion import BodyMotionAnalyzer
from josvision_lab.lab03.freeze import (FreezeRoundConsumer, evaluate_freeze_round,
                                        evaluate_freeze_rounds)
from josvision_lab.lab03.quietness import calibrate_quietness, quietness_decision
from josvision_lab.lab03.synthetic import TORSO_HEIGHT, make_joints, make_observation
from josvision_lab.lab03.commands import collect as lab03_collect

PERIOD = 33_333


def test_body_motion_arm_oracle_and_no_false_camera_flag():
    an = BodyMotionAnalyzer()
    amp = 0.06
    speeds, flags = [], []
    for i in range(60):
        t_us = i * PERIOD
        t_ms = t_us / 1000.0
        dy = amp * math.sin(2 * math.pi * 2.0 * t_ms / 1000.0)
        off = {"right_elbow": (0.0, dy * 0.5), "right_wrist": (0.0, dy)}
        m = an.feed(make_observation(i, t_us, make_joints(t_ms=t_ms, offsets=off)))
        if m["regions"]["arms"]["usable"]:
            speeds.append(m["regions"]["arms"]["speed_rel_s"])
        if i > 3:
            flags.append(m["camera_motion_suspected"])
    # oráculo analítico del centroide de la región de brazos (4 puntos: 2 fijos, codo 0.5dy, muñeca dy)
    oracle_peak = 0.375 * amp * (2 * math.pi * 2.0) / TORSO_HEIGHT
    assert abs(max(speeds) - oracle_peak) / oracle_peak < 0.2
    assert not any(flags)
    # regiones sin mover: tronco y piernas velocidad ~0 (o no usables al inicio)
    assert m["regions"]["legs"]["usable"] and m["regions"]["legs"]["speed_rel_s"] < 0.05


def test_camera_motion_flag_on_coherent_translation_and_reference_points():
    an = BodyMotionAnalyzer()
    flag = False
    for i in range(20):
        m = an.feed(make_observation(i, i * PERIOD, make_joints(translate=(0.01 * i, 0.0))))
        flag = flag or m["camera_motion_suspected"]
    assert flag is True and m["camera_reason"]
    # con puntos de referencia fijos el desplazamiento de cámara también se detecta
    an2 = BodyMotionAnalyzer()
    for i in range(10):
        pts = [(0.1 + 0.01 * i, 0.5), (0.9 + 0.01 * i, 0.5)]
        m2 = an2.feed(make_observation(i, i * PERIOD, make_joints()), reference_points=pts)
    assert m2["camera_motion_suspected"] is True and m2["camera_reason"] == "reference_points"


def test_body_motion_abstains_without_torso_scale():
    an = BodyMotionAnalyzer()
    joints = make_joints(hidden=("left_hip", "right_hip"))
    m = an.feed(make_observation(0, 0, joints))
    assert m["scale"] is None and m["scale_reason"] == "torso_unavailable"
    assert m["regions"]["trunk"]["usable"] is False and m["regions"]["trunk"]["speed_rel_s"] is None
    assert m["com_speed_rel_s"] is None


def test_quietness_calibration_proposal_and_abstention():
    rest = {r: [0.005 + 0.004 * (i % 5) for i in range(100)]
            for r in ("head", "trunk", "arms", "legs", "feet")}
    calib = calibrate_quietness(rest, margin_factor=1.5, min_threshold=0.02)
    thr = calib["proposed_threshold_rel_s"]
    assert thr >= 0.02 and calib["regions"]["arms"]["p99"] is not None
    assert max(rest["arms"]) <= thr
    speeds = {"trunk": {"usable": True, "reason": "", "speed_rel_s": 0.01},
              "arms": {"usable": True, "reason": "", "speed_rel_s": 0.01}}
    assert quietness_decision(speeds, thr)["state"] == "quiet"
    speeds["arms"]["speed_rel_s"] = thr * 2
    d = quietness_decision(speeds, thr)
    assert d["state"] == "moving" and d["motion_rel_s"] > thr
    # sin umbral o sin cobertura => abstención con motivo (nunca quieto)
    assert quietness_decision(speeds, None)["reason"] == "threshold_not_set"
    none = {"trunk": {"usable": False, "reason": "torso_unavailable", "speed_rel_s": None},
            "arms": {"usable": False, "reason": "torso_unavailable", "speed_rel_s": None}}
    d2 = quietness_decision(none, thr)
    assert d2["state"] == "unevaluated" and d2["reason"].startswith("low_coverage")


def test_freeze_round_grace_coverage_and_offsets():
    samples = [(i * PERIOD, 0.05 if i > 4 else 1.5, "moving" if i <= 4 else "quiet", "")
               for i in range(30)]          # movimiento solo al principio (gracia)
    r = evaluate_freeze_round(samples, 0, 30 * PERIOD, threshold_rel_s=0.5, grace_us=200_000)
    assert r["state"] == "safe"
    # movimiento fuera de la gracia => eliminado
    samples2 = [(i * PERIOD, 1.2 if i == 20 else 0.05, "", "") for i in range(30)]
    r2 = evaluate_freeze_round(samples2, 0, 30 * PERIOD, threshold_rel_s=0.5, grace_us=100_000)
    assert r2["state"] == "eliminated" and r2["first_motion_us"] == 20 * PERIOD
    # sin cobertura => sin evaluación
    samples3 = [(i * PERIOD, None, "unevaluated", "low_coverage") for i in range(30)]
    assert evaluate_freeze_round(samples3, 0, 30 * PERIOD,
                                 threshold_rel_s=0.5)["reason"] == "low_coverage"
    # desfases: ±100 ms dentro de t_err se evalúan; ±300 ms se abstienen
    rounds = [{"id": off, "start_us": 0, "end_us": 1_000_000, "truth": "legal", "offset_us": off}
              for off in (100_000, -100_000, 300_000, -300_000)]
    res = evaluate_freeze_rounds(rounds, samples2, threshold_rel_s=0.5, t_err_us=150_000)
    by = {r["offset_us"]: r["state"] for r in res["rounds"]}
    assert by[100_000] != "unevaluated" and by[-100_000] != "unevaluated"
    assert by[300_000] == "unevaluated" and by[-300_000] == "unevaluated"


def test_freeze_consumer_isolates_tracks_and_decoy_does_not_affect_player():
    cons = FreezeRoundConsumer(threshold_rel_s=0.5)
    session = Session(SessionConfig(session_id="lab03", profile="lab.minimal",
                                    capabilities=("observations",)),
                      VirtualClock("virtual:main"))
    assert session.add_consumer(cons).available
    for i in range(80):
        t = i * PERIOD
        session.ingest(make_observation(i, t, make_joints(noise=0.001), track_id="player"))
        # señuelo que se mueve mucho (cambia posiciones de brazos/piernas)
        off = {n: (0.002 * (i % 5), 0.002 * ((i * 3) % 5)) for n in make_joints()}
        session.ingest(make_observation(i, t, make_joints(offsets=off), track_id="decoy"))
    session.close("end_of_stream")
    res = cons.result()
    tracks = {k: v for k, v in res["tracks"].items()}
    player = [v for k, v in tracks.items() if "'player'" in k][0]
    decoy = [v for k, v in tracks.items() if "'decoy'" in k][0]
    assert player["final_state"] == "quiet"
    assert decoy["final_state"] in ("moving", "settling")
    # sin umbral el consumidor se abstiene
    cons2 = FreezeRoundConsumer(threshold_rel_s=None)
    cons2.on_sample(make_observation(0, 0, make_joints()), None)
    tr = next(iter(cons2.tracks.values()))
    assert tr["state"] == "unevaluated" and tr["reason"] == "threshold_not_set"


def test_lab03_synthetic_command_values():
    out = lab03_collect()
    assert out["body_motion"]["arm_speed_within_20pct"] is True
    assert out["body_motion"]["arm_only_camera_flag"] is False
    assert out["body_motion"]["coherent_translation_flagged"] is True
    assert out["quietness"]["mannequin_below_threshold"] is True
    c = out["freeze"]["counts"]
    assert c["false_eliminations"] == 0 and c["omissions"] == 0
    assert c["evaluated_ratio"] == 0.9 and c["unevaluated"] == 4
    off = out["freeze"]["offsets"]
    assert off["300000"] == "unevaluated" and off["-300000"] == "unevaluated"
    assert off["100000"] in ("safe", "eliminated") and off["-100000"] in ("safe", "eliminated")
