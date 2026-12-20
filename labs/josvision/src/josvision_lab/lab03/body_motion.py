"""LAB03.1 · Movimiento corporal relativo por región (tronco, cadera, pies, brazos, cabeza).

Todo se mide en «alturas de tronco por segundo» (unidades de alto de imagen): las distancias
horizontales se escalan por ``aspect = ancho/alto`` como en ``ArmAnalyzer``. Sin escala de
tronco fiable NO se calcula movimiento (motivo visible), nunca se devuelve 0.

Regiones y articulaciones representativas:
* ``head``: nariz, ojos, orejas
* ``trunk``: hombros y caderas (centroide)
* ``arms``: codos y muñecas
* ``legs``: rodillas y tobillos
* ``feet``: tobillos (apoyo)

``camera_motion_suspected``: si se aportan ``reference_points`` (puntos fijos del fondo)
se compara su desplazamiento; si no, se usa un heurístico prudente: varias regiones se
trasladan coherentemente con velocidad alta y su configuración relativa casi no cambia.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Optional

from josvision import Observation

REGION_JOINTS = {
    "head": ("nose", "left_eye", "right_eye", "left_ear", "right_ear"),
    "trunk": ("left_shoulder", "right_shoulder", "left_hip", "right_hip"),
    "arms": ("left_elbow", "right_elbow", "left_wrist", "right_wrist"),
    "legs": ("left_knee", "right_knee", "left_ankle", "right_ankle"),
    "feet": ("left_ankle", "right_ankle"),
}
REGIONS = tuple(REGION_JOINTS)


@dataclass(frozen=True)
class BodyMotionConfig:
    min_quality: float = 0.5
    window_us: int = 200_000
    camera_speed_rel_s: float = 0.5
    camera_coherence: float = 0.9
    camera_relative_change: float = 0.10
    max_window_samples: int = 64


@dataclass(frozen=True)
class RegionMotion:
    usable: bool
    reason: str
    speed_rel_s: Optional[float]
    vx: Optional[float]
    vy: Optional[float]


class BodyMotionAnalyzer:
    """Analizador incremental por pista: una llamada por observación ``body.pose2d``."""

    def __init__(self, config: Optional[BodyMotionConfig] = None):
        self.cfg = config or BodyMotionConfig()
        self._tracks: dict = {}
        self.invocations = 0

    def _scale(self, joints, asp):
        def pos(name):
            j = joints.get(name)
            if j is None or not j.visible or j.q < self.cfg.min_quality:
                return None
            return (j.x * asp, j.y)
        sh = [pos("left_shoulder"), pos("right_shoulder")]
        hp = [pos("left_hip"), pos("right_hip")]
        if any(p is None for p in sh + hp):
            return None, "torso_unavailable"
        shx = (sh[0][0] + sh[1][0]) / 2.0
        shy = (sh[0][1] + sh[1][1]) / 2.0
        hpx = (hp[0][0] + hp[1][0]) / 2.0
        hpy = (hp[0][1] + hp[1][1]) / 2.0
        d = math.hypot(shx - hpx, shy - hpy)
        if d < 0.05:
            return None, "scale_unreliable"
        return d, ""

    def _regions(self, joints, asp):
        out = {}
        pts = {}
        for r, names in REGION_JOINTS.items():
            ps = []
            for n in names:
                j = joints.get(n)
                if j is not None and j.visible and j.q >= self.cfg.min_quality and j.x is not None:
                    ps.append((j.x * asp, j.y))
                    pts[n] = (j.x * asp, j.y)
            if not ps:
                out[r] = None
            else:
                out[r] = (sum(p[0] for p in ps) / len(ps), sum(p[1] for p in ps) / len(ps))
        return out, pts

    def feed(self, obs: Observation, reference_points=None) -> dict:
        self.invocations += 1
        key = obs.track_key()
        tr = self._tracks.setdefault(key, {"history": deque(maxlen=self.cfg.max_window_samples),
                                           "last_ref": None})
        t = obs.t_origin_us
        ttl = {"t_us": t, "scale": None, "scale_reason": "", "com_speed_rel_s": None,
               "regions": {}, "camera_motion_suspected": False,
               "camera_reason": "no_data" if obs.status == "no_subject" else ""}
        if obs.status == "no_subject":
            for r in REGIONS:
                ttl["regions"][r] = {"usable": False, "reason": "no_subject", "speed_rel_s": None,
                                     "vx": None, "vy": None}
            ttl["scale_reason"] = "no_subject"
            return ttl
        joints = obs.joints()
        asp = obs.aspect
        scale, reason = self._scale(joints, asp)
        ttl["scale"], ttl["scale_reason"] = scale, reason
        if scale is None:
            for r in REGIONS:
                ttl["regions"][r] = {"usable": False, "reason": reason, "speed_rel_s": None,
                                     "vx": None, "vy": None}
            return ttl
        cur, pts = self._regions(joints, asp)
        hist = tr["history"]
        # velocidad por región frente a la muestra más antigua dentro de la ventana (o la previa)
        prev = None
        for (pt, pcur) in reversed(hist):
            if pcur is not None and (t - pt) <= self.cfg.window_us:
                prev = (pt, pcur)
                break
        if prev is None and hist:
            for (pt, pcur) in reversed(hist):
                if pcur is not None and 0 < (t - pt) <= max(self.cfg.window_us * 4, 1_000_000):
                    prev = (pt, pcur)
                    break
        speeds = {}
        usable_speeds = []
        for r in REGIONS:
            p = cur.get(r)
            if p is None:
                ttl["regions"][r] = {"usable": False, "reason": "points_missing",
                                     "speed_rel_s": None, "vx": None, "vy": None}
                continue
            if prev is None or prev[1].get(r) is None:
                ttl["regions"][r] = {"usable": False, "reason": "insufficient_history",
                                     "speed_rel_s": None, "vx": None, "vy": None}
                continue
            dt_s = (t - prev[0]) / 1_000_000.0
            if dt_s <= 0:
                ttl["regions"][r] = {"usable": False, "reason": "non_positive_dt",
                                     "speed_rel_s": None, "vx": None, "vy": None}
                continue
            vx = (p[0] - prev[1][r][0]) / dt_s / scale
            vy = (p[1] - prev[1][r][1]) / dt_s / scale
            sp = math.hypot(vx, vy)
            speeds[r] = (sp, vx, vy)
            usable_speeds.append(sp)
            ttl["regions"][r] = {"usable": True, "reason": "", "speed_rel_s": round(sp, 5),
                                 "vx": round(vx, 5), "vy": round(vy, 5)}
        # centro de masa aproximado: centroide de regiones disponibles
        if usable_speeds:
            ttl["com_speed_rel_s"] = round(max(usable_speeds), 5)
        # movimiento de cámara
        if reference_points is not None:
            ref = tuple((float(x), float(y)) for x, y in reference_points)
            if tr["last_ref"] is not None and t > tr["last_ref"][0]:
                dt_s = (t - tr["last_ref"][0]) / 1_000_000.0
                disps = [math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(ref, tr["last_ref"][1])]
                if disps:
                    med = sorted(disps)[len(disps) // 2]
                    cam_sp = med / dt_s / scale
                    ttl["camera_motion_suspected"] = cam_sp > self.cfg.camera_speed_rel_s
                    ttl["camera_reason"] = "reference_points" if ttl["camera_motion_suspected"] else ""
            tr["last_ref"] = (t, ref)
        else:
            # heurístico sin fondo: traslación coherente de regiones con configuración estable
            moving = [(sp, vx, vy) for sp, vx, vy in speeds.values()
                      if sp > self.cfg.camera_speed_rel_s]
            if len(moving) >= 3:
                ref_sp, ref_vx, ref_vy = moving[0]
                cos = [((vx * ref_vx + vy * ref_vy) / ((sp * ref_sp) or 1.0)) for sp, vx, vy in moving]
                rel_change = self._relative_change(prev[1], cur)
                if min(cos) >= self.cfg.camera_coherence and rel_change < self.cfg.camera_relative_change:
                    ttl["camera_motion_suspected"] = True
                    ttl["camera_reason"] = "coherent_translation_no_reference_points"
        hist.append((t, {r: cur[r] for r in REGIONS if cur.get(r) is not None}))
        while hist and t - hist[0][0] > max(self.cfg.window_us * 4, 1_000_000):
            hist.popleft()
        return ttl

    @staticmethod
    def _relative_change(prev, cur):
        pairs = [r for r in cur if cur.get(r) is not None and prev.get(r) is not None]
        if len(pairs) < 2:
            return 1.0
        changes = []
        for i in range(len(pairs)):
            for j in range(i + 1, len(pairs)):
                a, b = pairs[i], pairs[j]
                d0 = math.hypot(cur[a][0] - cur[b][0], cur[a][1] - cur[b][1])
                d1 = math.hypot(prev[a][0] - prev[b][0], prev[a][1] - prev[b][1])
                if d0 > 1e-6:
                    changes.append(abs(d0 - d1) / d0)
        return max(changes) if changes else 1.0
