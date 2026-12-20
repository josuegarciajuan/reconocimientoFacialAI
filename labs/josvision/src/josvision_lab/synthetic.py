"""Fuente sintética determinista de brazos (proveedor de LAB00).

La salida son SOLO observaciones ``body.pose2d``: no contienen nombres de escenario ni etiquetas.
Convención anatómica: la persona mira a cámara; su hombro izquierdo cae a la DERECHA de la imagen.
Cada coordenada se redondea a 6 decimales para que una semilla produzca bytes idénticos.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import asdict, dataclass, field
from typing import Optional

from josvision import Observation

PROVIDER = "josvision_lab.synthetic"
PROVIDER_VERSION = "1"
CLOCK = "virtual:main"


@dataclass(frozen=True)
class Seg:
    """Tramo [t0,t1) en ms en que una muñeca sigue una pose en lugar de la de reposo."""
    side: str                       # left | right
    t0_ms: float
    t1_ms: float
    level: object = "up"            # "up" | "rest" | y normalizada (float)
    x: Optional[float] = None       # x normalizada absoluta (None = junto al hombro)
    amp: float = 0.0                # oscilación en y
    period_ms: float = 0.0


@dataclass(frozen=True)
class ScenarioSpec:
    name: str
    duration_ms: float
    rate_hz: float = 20.0
    seed: int = 0
    jitter_ms: float = 0.0
    shoulder_y: float = 0.40
    shoulder_dx: float = 0.30
    center_x: float = 0.50
    rest_y: float = 0.70
    up_y: float = 0.20
    frame_size: tuple = (1000, 1000)
    quality: float = 0.9
    noise: float = 0.0
    segs: tuple = ()
    hidden: tuple = ()              # (joint, t0_ms, t1_ms)
    low_q: tuple = ()               # (joint, t0_ms, t1_ms)
    gaps: tuple = ()                # (t0_ms, t1_ms): sin muestras
    no_subject: tuple = ()          # (t0_ms, t1_ms)
    delay_ms: float = 0.0
    delays: tuple = ()              # (t0_ms, t1_ms, delay_ms)
    duplicates: tuple = ()          # tiempos (ms) cuya muestra se entrega dos veces
    t_err_ms: float = 0.0
    source_id: str = "synthetic-cam-0"
    session_id: str = "sess-synthetic"
    track_id: str = "t0"
    generation: int = 0

    def spec_hash(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, default=str).encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["frame_size"] = list(self.frame_size)
        return d


class _Rng:
    """PRNG propio (splitmix64) para que la semilla sea estable entre versiones de Python."""
    def __init__(self, seed: int):
        self.s = (seed * 0x9E3779B97F4A7C15 + 0x1234567) & 0xFFFFFFFFFFFFFFFF

    def next(self) -> float:
        self.s = (self.s + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = self.s
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        return ((z ^ (z >> 31)) >> 11) / float(1 << 53)

    def sym(self) -> float:
        return self.next() * 2 - 1


def sample_times_us(spec: ScenarioSpec) -> list:
    period = 1_000_000.0 / spec.rate_hz
    rng = _Rng(spec.seed)
    out, k, end = [], 0, int(round(spec.duration_ms * 1000))
    while True:
        t = int(round(k * period))
        if t > end:
            break
        if spec.jitter_ms and k > 0:
            t += int(round(rng.sym() * spec.jitter_ms * 1000))
            if out and t <= out[-1]:
                t = out[-1] + 1000
        if not any(int(g0 * 1000) <= t < int(g1 * 1000) for g0, g1 in spec.gaps):
            out.append(t)
        k += 1
    return out


def _in(windows, joint, t_ms):
    return any(j == joint and a <= t_ms < b for j, a, b in windows)


def _wrist(spec: ScenarioSpec, side: str, t_ms: float):
    y, x = spec.rest_y, None
    for s in spec.segs:
        if s.side == side and s.t0_ms <= t_ms < s.t1_ms:
            lvl = s.level
            y = spec.up_y if lvl == "up" else spec.rest_y if lvl == "rest" else float(lvl)
            if s.amp and s.period_ms:
                y += s.amp * math.sin(2 * math.pi * (t_ms - s.t0_ms) / s.period_ms)
            x = s.x
    return y, x


class SyntheticArmSource:
    """Genera observaciones de hombros, codos y muñecas. ``produced`` cuenta las llamadas al generador."""

    source_id: str

    def __init__(self, spec: ScenarioSpec):
        if os.environ.get("JOSVISION_FORBID_PROVIDER"):
            raise RuntimeError("proveedor original invocado durante una reproducción (prohibido)")
        self.spec = spec
        self.source_id = spec.source_id
        self.produced = 0
        self.delivered = 0
        self.closed = False

    def info(self) -> dict:
        s = self.spec
        return {"source_id": s.source_id, "origin": "synthetic", "provider": PROVIDER,
                "provider_version": PROVIDER_VERSION, "seed": s.seed, "scenario": s.name,
                "scenario_hash": s.spec_hash(), "clock": CLOCK}

    def _make(self, seq: int, t_us: int, rng: _Rng) -> Observation:
        s, t_ms = self.spec, t_us / 1000.0
        w, h = s.frame_size
        r = lambda v: round(v, 6)
        empty = any(a <= t_ms < b for a, b in s.no_subject)
        delay = s.delay_ms
        for a, b, d in s.delays:
            if a <= t_ms < b:
                delay = d
        common = dict(
            obs_id=f"{s.source_id}:g{s.generation}:{seq}", seq=seq, session_id=s.session_id,
            source_id=s.source_id, generation=s.generation, track_id=s.track_id, kind="body.pose2d",
            origin="synthetic", nature="observed", t_origin_us=t_us, clock=CLOCK,
            t_err_us=int(round(s.t_err_ms * 1000)), frame="image_norm", frame_size=(w, h),
            t_recv_us=t_us + int(round(delay * 1000)), recv_clock=CLOCK,
            provenance={"provider": PROVIDER, "version": PROVIDER_VERSION, "seed": s.seed})
        if empty:
            return Observation(data={"joints": {}}, status="no_subject", quality=0.0, **common)
        half = s.shoulder_dx / 2
        sh = {"left": (s.center_x + half, s.shoulder_y), "right": (s.center_x - half, s.shoulder_y)}
        joints = {}
        for side in ("left", "right"):
            wy, wx = _wrist(s, side, t_ms)
            sx, sy = sh[side]
            wx = sx + (0.02 if side == "left" else -0.02) if wx is None else wx
            ex, ey = (sx + wx) / 2, (sy + wy) / 2
            pts = {f"{side}_shoulder": (sx, sy), f"{side}_elbow": (ex, ey), f"{side}_wrist": (wx, wy)}
            for name, (x, y) in pts.items():
                if s.noise:
                    x += rng.sym() * s.noise
                    y += rng.sym() * s.noise
                q = s.quality
                if _in(s.low_q, name, t_ms):
                    q = 0.3
                if _in(s.hidden, name, t_ms):
                    joints[name] = {"x": None, "y": None, "visible": False, "q": 0.0}
                else:
                    joints[name] = {"x": r(min(1.0, max(0.0, x))), "y": r(min(1.0, max(0.0, y))),
                                    "visible": True, "q": q}
        return Observation(data={"joints": joints}, status="ok", quality=s.quality, **common)

    def __iter__(self):
        s = self.spec
        rng = _Rng(s.seed + 7919)
        batch = []
        for seq, t in enumerate(sample_times_us(s)):
            obs = self._make(seq, t, rng)
            self.produced += 1
            batch.append(obs)
            if any(int(round(d * 1000)) == t for d in s.duplicates):
                batch.append(obs)
        # cronología de entrega: orden de recepción (estable)
        batch.sort(key=lambda o: (o.t_recv_us, o.seq))
        for o in batch:
            self.delivered += 1
            yield o

    def close(self) -> None:
        self.closed = True
