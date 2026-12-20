"""LAB05.2 · Forma y amplitud por separado (invariancia a escala y orientación justificable).

* Forma: ángulos de codo y hombro + dirección del vector hombro→muñeca normalizado por la
  longitud de tronco. Invariante a traslación y escala.
* Amplitud: altura relativa de la muñeca respecto del hombro dividida por el tronco
  (componente aparte; no se confunde con la forma).
* Articulación oculta o de baja calidad ⇒ componente «sin evaluar» (nunca 0).
"""
from __future__ import annotations

import math

from josvision import JOINTS


def _pos(joints, name, aspect=1.0, min_q=0.5):
    j = joints.get(name)
    if j is None or not j.visible or j.q < min_q or j.x is None or j.y is None:
        return None
    return (j.x * aspect, j.y)


def _angle_deg(a, b, c):
    # ángulo en b entre los vectores b→a y b→c
    v1 = (a[0] - b[0], a[1] - b[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    n1 = math.hypot(*v1); n2 = math.hypot(*v2)
    if n1 < 1e-9 or n2 < 1e-9:
        return None
    cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos))


def torso_scale(joints, aspect=1.0, min_q=0.5):
    sh = [_pos(joints, "left_shoulder", aspect, min_q), _pos(joints, "right_shoulder", aspect, min_q)]
    hp = [_pos(joints, "left_hip", aspect, min_q), _pos(joints, "right_hip", aspect, min_q)]
    if any(p is None for p in sh + hp):
        return None
    shx = (sh[0][0] + sh[1][0]) / 2.0; shy = (sh[0][1] + sh[1][1]) / 2.0
    hpx = (hp[0][0] + hp[1][0]) / 2.0; hpy = (hp[0][1] + hp[1][1]) / 2.0
    d = math.hypot(shx - hpx, shy - hpy)
    return d if d >= 0.05 else None


def side_features(joints, side, *, aspect=1.0, min_q=0.5):
    """Devuelve ``{"ok": bool, "missing": [...], "features": {...}}`` para un lado."""
    need = [f"{side}_shoulder", f"{side}_elbow", f"{side}_wrist", "left_shoulder",
            "right_shoulder", "left_hip", "right_hip"]
    missing = [n for n in need if _pos(joints, n, aspect, min_q) is None]
    scale = torso_scale(joints, aspect, min_q)
    if missing or scale is None:
        return {"ok": False, "missing": missing if missing else ["torso_scale"], "features": None,
                "amplitude": None}
    sh = _pos(joints, f"{side}_shoulder", aspect, min_q)
    el = _pos(joints, f"{side}_elbow", aspect, min_q)
    wr = _pos(joints, f"{side}_wrist", aspect, min_q)
    other_sh = _pos(joints, f"{'right' if side == 'left' else 'left'}_shoulder", aspect, min_q)
    hip = _pos(joints, f"{side}_hip", aspect, min_q)
    elbow_angle = _angle_deg(sh, el, wr)
    shoulder_angle = _angle_deg(hip, sh, el)
    # dirección hombro→muñeca normalizada por el tronco (inmune a escala)
    vx = (wr[0] - sh[0]) / scale
    vy = (wr[1] - sh[1]) / scale
    norm = math.hypot(vx, vy) or 1.0
    amp = (sh[1] - wr[1]) / scale          # altura relativa (positiva = muñeca arriba)
    return {"ok": True, "missing": [], "amplitude": round(amp, 5),
            "features": {"elbow_angle_deg": None if elbow_angle is None else round(elbow_angle, 4),
                         "shoulder_angle_deg": None if shoulder_angle is None else round(shoulder_angle, 4),
                         "wrist_dir": [round(vx / norm, 5), round(vy / norm, 5)]}}


def _shape_similarity(ref_f, obs_f):
    if (ref_f is None or obs_f is None or
            ref_f.get("elbow_angle_deg") is None or obs_f.get("elbow_angle_deg") is None or
            ref_f.get("shoulder_angle_deg") is None or obs_f.get("shoulder_angle_deg") is None):
        return None
    ang_diff = (abs(ref_f["elbow_angle_deg"] - obs_f["elbow_angle_deg"]) +
                abs(ref_f["shoulder_angle_deg"] - obs_f["shoulder_angle_deg"])) / 2.0
    angle_sim = max(0.0, 1.0 - ang_diff / 180.0)
    dot = ref_f["wrist_dir"][0] * obs_f["wrist_dir"][0] + ref_f["wrist_dir"][1] * obs_f["wrist_dir"][1]
    dir_sim = max(0.0, min(1.0, dot))          # coseno de dirección (0..1)
    return round(0.5 * angle_sim + 0.5 * dir_sim, 5)


def compare_movement(movement: dict, ref_joints: dict, obs_joints: dict, *,
                     aspect: float = 1.0, min_q: float = 0.5) -> dict:
    """Compara una ejecución con ``ref_joints`` para un movimiento de la coreografía."""
    side = movement.get("side")
    sides = ["left", "right"] if side == "both" else [side]
    if any(s not in ("left", "right") for s in sides):
        return {"shape_score": None, "amplitude": None, "amplitude_ok": None,
                "unevaluated": ["side"], "components": {}}
    scores, amps, unevaluated, components = [], [], [], {}
    for s in sides:
        rf = side_features(ref_joints, s, aspect=aspect, min_q=min_q)
        of = side_features(obs_joints, s, aspect=aspect, min_q=min_q)
        if not rf["ok"] or not of["ok"]:
            unevaluated += [f"{s}:{m}" for m in (rf["missing"] + of["missing"])] or [f"{s}:points_missing"]
            components[s] = {"evaluated": False}
            continue
        sim = _shape_similarity(rf["features"], of["features"])
        if sim is None:
            unevaluated.append(f"{s}:angle_missing")
            components[s] = {"evaluated": False}
            continue
        scores.append(sim)
        amps.append(of["amplitude"])
        components[s] = {"evaluated": True, "shape_score": sim,
                         "amplitude": of["amplitude"], "reference_amplitude": rf["amplitude"]}
    if unevaluated or not scores:
        return {"shape_score": None, "amplitude": None, "amplitude_ok": None,
                "unevaluated": sorted(set(unevaluated)) or ["points_missing"],
                "components": components}
    amp = round(sum(amps) / len(amps), 5) if side == "both" else amps[0]
    amp_cfg = movement.get("amplitude") or {}
    lo, hi = amp_cfg.get("min_rel", 0.0), amp_cfg.get("max_rel", float("inf"))
    return {"shape_score": round(sum(scores) / len(scores), 5), "amplitude": amp,
            "amplitude_ok": bool(lo <= amp <= hi), "unevaluated": [], "components": components}
