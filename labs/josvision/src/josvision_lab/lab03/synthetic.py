"""Cuerpo sintético completo (17 puntos) para las pruebas de LAB03, sin cámara ni datos reales."""
from __future__ import annotations

import math

from josvision import JOINTS, Joint, Observation

# Diseño de control (en unidades normalizadas, frame cuadrado aspect=1):
#   cabeza y=0.12, hombros y=0.30, caderas y=0.62, rodillas y=0.80, tobillos y=0.92
#   altura de tronco = 0.32
BASE = {
    "nose": (0.50, 0.10), "left_eye": (0.52, 0.09), "right_eye": (0.48, 0.09),
    "left_ear": (0.54, 0.10), "right_ear": (0.46, 0.10),
    "left_shoulder": (0.65, 0.30), "right_shoulder": (0.35, 0.30),
    "left_elbow": (0.67, 0.42), "right_elbow": (0.33, 0.42),
    "left_wrist": (0.68, 0.54), "right_wrist": (0.32, 0.54),
    "left_hip": (0.60, 0.62), "right_hip": (0.40, 0.62),
    "left_knee": (0.60, 0.80), "right_knee": (0.40, 0.80),
    "left_ankle": (0.60, 0.92), "right_ankle": (0.40, 0.92),
}
TORSO_HEIGHT = 0.32


def make_joints(*, t_ms: float = 0.0, offsets=None, translate=(0.0, 0.0),
                hidden=(), low_q=(), noise: float = 0.0, quality: float = 0.9) -> dict:
    """Devuelve ``{nombre: Joint}``. ``offsets``: ``{joint: (dx, dy)}`` adicional."""
    offsets = offsets or {}
    dx, dy = translate
    out = {}
    for i, name in enumerate(JOINTS):
        x, y = BASE[name]
        ox, oy = offsets.get(name, (0.0, 0.0))
        x = x + dx + ox + (noise * math.sin(t_ms / 37.0 + i))
        y = y + dy + oy + (noise * math.cos(t_ms / 53.0 + i))
        x = min(1.0, max(0.0, x))
        y = min(1.0, max(0.0, y))
        if name in hidden:
            out[name] = Joint(None, None, False, 0.0)
        else:
            q = 0.25 if name in low_q else quality
            out[name] = Joint(round(x, 6), round(y, 6), True, q)
    return out


def make_observation(seq: int, t_us: int, joints: dict, *, track_id: str = "player",
                     source_id: str = "lab03-syn", session_id: str = "lab03",
                     frame_size=(1000, 1000)) -> Observation:
    data = {"joints": {n: {"x": j.x, "y": j.y, "visible": j.visible, "q": j.q}
                       for n, j in joints.items()}}
    return Observation(
        obs_id=f"{source_id}:g0:{seq}", seq=seq, session_id=session_id, source_id=source_id,
        generation=0, track_id=track_id, kind="body.pose2d", origin="synthetic",
        nature="observed", t_origin_us=int(t_us), clock="virtual:main", t_err_us=0,
        frame="image_norm", frame_size=frame_size, data=data, status="ok", quality=0.9,
        t_recv_us=int(t_us), recv_clock="virtual:main",
    )
