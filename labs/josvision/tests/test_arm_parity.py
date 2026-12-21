"""RT-00/19.9: paridad del tracker de brazos JS (banco) con arms.py (canonico).

La regla canonica vive en packages/josvision/src/josvision/arms.py. El banco
del navegador mantiene una copia en JS con la misma semantica; esta prueba
ejecuta el MISMO escenario (incluidas perdidas de muñeca, gestos breves,
interrupciones > 250 ms, eventos bilaterales y tick sin muestras) en ambos y
exige identidad en la cronologia de episodios.
"""
import json
import os
import shutil
import subprocess

import pytest

from josvision import ArmAnalyzer, ArmConfig, Observation

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CLI = os.path.join(LAB, "tools", "arm_tracker_cli.js")
MEDIAPIPE_INDEX = {
    "nose": 0, "left_eye": 2, "right_eye": 5, "left_ear": 7, "right_ear": 8,
    "left_shoulder": 11, "right_shoulder": 12, "left_elbow": 13, "right_elbow": 14,
    "left_wrist": 15, "right_wrist": 16, "left_hip": 23, "right_hip": 24,
    "left_knee": 25, "right_knee": 26, "left_ankle": 27, "right_ankle": 28,
}
JOINTS = tuple(MEDIAPIPE_INDEX)

STAND = {
    0: (0.50, 0.12), 1: (0.49, 0.11), 2: (0.48, 0.11), 3: (0.47, 0.12),
    4: (0.51, 0.11), 5: (0.52, 0.11), 6: (0.53, 0.12), 7: (0.45, 0.13), 8: (0.55, 0.13),
    9: (0.49, 0.14), 10: (0.51, 0.14),
    11: (0.42, 0.22), 12: (0.58, 0.22),
    13: (0.39, 0.36), 14: (0.61, 0.36),
    15: (0.37, 0.50), 16: (0.63, 0.50),
    23: (0.44, 0.55), 24: (0.56, 0.55),
    25: (0.44, 0.73), 26: (0.56, 0.73),
    27: (0.44, 0.92), 28: (0.56, 0.92),
}


def make_pose(left_up=False, right_up=False, hide=None):
    points = dict(STAND)
    if left_up:
        points[13] = (0.34, 0.22)
        points[15] = (0.36, 0.07)
    if right_up:
        points[14] = (0.66, 0.22)
        points[16] = (0.64, 0.07)
    pose = []
    for i in range(33):
        x, y = points.get(i, (0.5, 0.5))
        vis = 0.95
        if hide is not None and i == hide:
            vis = 0.1
        pose.append({"x": x, "y": y, "z": 0, "visibility": vis, "presence": vis})
    return pose


def scenario():
    """Escenario reproducible en milisegundos."""
    samples = []  # {"t_ms", "pose", "scene", "tick"}

    def add(t_ms, pose=None, scene=None, tick=None):
        samples.append({"t_ms": t_ms, "pose": pose, "scene": scene or {"status": "ok"},
                        "tick": tick})

    def stand(t): add(t, make_pose())
    def right(t): add(t, make_pose(right_up=True))
    def left(t): add(t, make_pose(left_up=True))
    def both(t): add(t, make_pose(left_up=True, right_up=True))
    def hide_right(t): add(t, make_pose(right_up=True, hide=16))

    # base estable (baseline conocido)
    stand(0); stand(100); stand(200)
    # gesto derecho confirmado y bajada
    right(300); right(400); right(450); right(500)
    hide_right(600); hide_right(650); right(700)          # muñeca perdida, vuelve a tiempo
    stand(800); stand(900); stand(1000); stand(1050)      # lowering >= 200 ms -> released
    # perdida prolongada de muñeca -> signal_lost (NUNCA released)
    right(1200); right(1350); right(1400)
    hide_right(1500); hide_right(1700); hide_right(1900)
    stand(2000)
    # gesto bilateral
    both(2200); both(2300); both(2400); both(2500)
    right(2600)                                            # baja el izquierdo
    stand(2700); stand(2900); stand(3000)
    # gesto breve que no se confirma
    right(3200); stand(3300)
    # perdida de sujeto
    right(3500); right(3700); right(3750)
    add(3900, pose=None, scene={"status": "no_subject", "reason": "no_subject"})
    # sin muestras: tick cierra por signal_lost
    right(4100); right(4250); right(4300)
    add(4800, tick=4800)
    return samples


def run_js(samples):
    payload = {
        "samples": [
            ({"t_ms": s["tick"], "tick": s["tick"]} if s.get("tick") is not None else
             {"t_ms": s["t_ms"], "pose": s["pose"], "scene": s["scene"], "aspect": 1})
            for s in samples
        ]
    }
    out = subprocess.run(["node", CLI], input=json.dumps(payload), capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    events = []
    for e in data["events"]:
        events.append({
            "type": e["type"], "phase": e["phase"], "side": e["side"],
            "at_us": int(round(e["at"] * 1000)), "start_us": int(round(e["start"] * 1000)),
            "end_us": None if e.get("end") is None else int(round(e["end"] * 1000)),
            "reason": e.get("reason"), "start_observed": bool(e.get("startObserved", True)),
        })
    return events


def obs_for(sample, seq):
    t_us = int(round(sample["t_ms"] * 1000))
    common = dict(obs_id=f"o{seq}", seq=seq, session_id="s1", source_id="cam1", generation=1,
                  track_id="p1", kind="body.pose2d", origin="synthetic", nature="observed",
                  t_origin_us=t_us, clock="virtual:main", t_err_us=0, frame="image_norm",
                  frame_size=(480, 480))
    if sample.get("pose") is None:
        return Observation(data={"joints": {}}, status="no_subject", **common)
    pose = sample["pose"]
    joints = {}
    for name in JOINTS:
        p = pose[MEDIAPIPE_INDEX[name]]
        visible = p["visibility"] >= 0.5
        joints[name] = {"x": p["x"] if visible else None, "y": p["y"] if visible else None,
                        "visible": visible, "q": p["visibility"]}
    return Observation(data={"joints": joints}, status="ok", **common)


def run_python(samples):
    analyzer = ArmAnalyzer(ArmConfig(), episodes=True)
    events = []
    seq = 0
    for s in samples:
        if s.get("tick") is not None:
            events += analyzer.tick(int(round(s["tick"] * 1000)), "virtual:main")
            continue
        seq += 1
        _metrics, evs = analyzer.feed(obs_for(s, seq))
        events += evs
    out = []
    for e in events:
        out.append({
            "type": e.type, "phase": e.phase, "side": e.attrs.get("side"),
            "at_us": e.at_us, "start_us": e.start_us, "end_us": e.end_us,
            "reason": e.closure_reason, "start_observed": bool(e.start_observed),
        })
    return out


def _sorted(events):
    return sorted(events, key=lambda e: (e["at_us"], e["type"], e["side"] or "", e["phase"]))


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_js_arm_tracker_matches_canonical_arms_py():
    samples = scenario()
    js_events = _sorted(run_js(samples))
    py_events = _sorted(run_python(samples))
    assert js_events == py_events
    # comprobaciones de comportamiento que el escenario debe demostrar
    assert any(e["reason"] == "signal_lost" and e["side"] == "right" for e in js_events)
    assert any(e["reason"] == "released" and e["side"] == "right" for e in js_events)
    assert any(e["reason"] == "subject_lost" for e in js_events)
    assert any(e["type"] == "arms.raised_both" and e["phase"] == "confirmed" for e in js_events)
    # perdida de muñeca nunca se convierte en 'released'
    hidden_close = [e for e in js_events if e["reason"] == "signal_lost"]
    assert hidden_close and all(e["type"] == "arm.raised" for e in hidden_close)
    # gesto breve de 100 ms no genera episodio confirmado
    brief_window = [e for e in js_events if 3_200_000 <= e["start_us"] < 3_400_000]
    assert not any(e["phase"] == "confirmed" for e in brief_window)
