"""Análisis opcional de brazos (módulo del paquete, activable por capacidad).

Capacidades:  ``arm.metrics`` (medidas por muestra) y ``arm.episodes`` (episodios confirmados).
Entrada: SOLO observaciones ``body.pose2d``. Nada de nombres de escenario ni etiquetas.

Unidades: posiciones en "unidades de alto de imagen" (x·ancho/alto, y), de modo que una
unidad horizontal equivale a una vertical aunque el fotograma sea rectangular. La escala
corporal es la distancia entre hombros en esas unidades; márgenes y velocidades son relativos a ella.

Elevación (altura relativa ``h = (y_hombro - y_muñeca)/escala``, positiva = muñeca por encima):
  compatible-alto  : h >= +margen_entrada
  compatible-bajo  : h <= -margen_salida
  neutro           : entre ambos (histéresis: no cambia el estado)
Confirmación de inicio: primera muestra con continuidad compatible-alto >= min_raise.
Confirmación de fin   : primera muestra con continuidad compatible-bajo >= min_lower.
La elevación y el desplazamiento son INDEPENDIENTES: una mano quieta en alto es "raised" y "still";
una mano que se mueve por debajo del hombro no es "raised".
"""
from __future__ import annotations

import hashlib
import math
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Optional

from .jsonio import dumps
from .types import Event, Observation

SIDES = ("left", "right")
MOTION_JOINTS = ("left_wrist", "right_wrist", "left_elbow", "right_elbow")


@dataclass(frozen=True)
class ArmConfig:
    margin_in_rel: float = 0.2       # × escala (0,06 con hombros separados 0,30)
    margin_out_rel: float = 0.2
    min_raise_us: int = 150_000
    min_lower_us: int = 200_000
    max_gap_us: int = 250_000        # hueco máximo entre muestras utilizables durante un episodio
    min_quality: float = 0.5
    min_scale: float = 0.05          # unidades de alto de imagen
    window_us: int = 2_000_000
    max_window_samples: int = 256
    rule_version: str = "arms-1"

    def params_hash(self) -> str:
        return hashlib.sha256(dumps(asdict(self)).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class SideMetrics:
    usable: bool
    reason: str                      # "" si usable
    h_rel: Optional[float]
    cls: str                         # raised | lowered | neutral | unknown
    wrist_speed_rel_s: Optional[float]
    phase: str                       # idle | rising | raised | lowering


@dataclass(frozen=True)
class ArmMetrics:
    t_us: int
    obs_id: str
    scale: Optional[float]
    scale_reason: str                # "" si hay escala fiable
    left: SideMetrics
    right: SideMetrics
    motion_rel_s: Optional[float]    # máximo entre articulaciones de brazo utilizables
    joint_speed_rel_s: dict = field(default_factory=dict)

    def side(self, s: str) -> SideMetrics:
        return self.left if s == "left" else self.right


class _Arm:
    def __init__(self):
        self.phase = "idle"          # idle | rising | raised | lowering
        self.since: Optional[int] = None
        self.known_baseline = False
        self.start_observed = True
        self.start_us: Optional[int] = None
        self.last_valid_us: Optional[int] = None
        self.last_valid_obs: Optional[str] = None
        self.refs: dict = {}
        self.confirmed = False
        self.end_candidate_obs: Optional[str] = None

    def reset(self, known: bool):
        self.phase, self.since, self.confirmed = "idle", None, False
        self.start_us, self.refs, self.known_baseline = None, {}, known
        self.end_candidate_obs = None


class _Track:
    def __init__(self, cfg: ArmConfig):
        self.arms = {s: _Arm() for s in SIDES}
        self.window: deque = deque(maxlen=cfg.max_window_samples)
        self.last_obs_id: Optional[str] = None
        self.both: Optional[dict] = None


class ArmAnalyzer:
    """Etapa compartida: se invoca UNA vez por muestra admitida, para todos los consumidores."""

    metrics_cap = "arm.metrics"
    episodes_cap = "arm.episodes"

    def __init__(self, config: ArmConfig | None = None, *, episodes: bool = True):
        self.cfg = config or ArmConfig()
        self.episodes = episodes
        self.invocations = 0
        self._tracks: dict = {}
        self._rule = {"name": "arm.raised", "version": self.cfg.rule_version,
                      "params_hash": self.cfg.params_hash(), "params": asdict(self.cfg)}

    # ------------------------------------------------------------------ utilidades
    def window_size(self, key=None) -> int:
        if key is not None:
            t = self._tracks.get(key)
            return len(t.window) if t else 0
        return max((len(t.window) for t in self._tracks.values()), default=0)

    def drop_track(self, key) -> None:
        self._tracks.pop(key, None)

    def _event(self, tr_key, clock, typ, phase, at, start, end, last_obs, s_obs, e_obs,
               reason, side, refs, quality=None) -> Event:
        sess, src, gen, trk = tr_key
        eid = f"{typ}:{sess}:{src}:g{gen}:{trk}:{side}:{start}"
        return Event(
            event_id=eid, type=typ, phase=phase, session_id=sess, source_id=src, generation=gen,
            track_id=trk, clock=clock, at_us=at, start_us=start, end_us=end, last_observed_us=last_obs,
            start_observed=s_obs, end_observed=e_obs, closure_reason=reason,
            attrs={"side": side}, refs=refs, quality=quality, rule=self._rule)

    # ------------------------------------------------------------------ alimentación
    def feed(self, obs: Observation) -> tuple:
        """Devuelve ``(ArmMetrics, [Event])``."""
        self.invocations += 1
        cfg = self.cfg
        key = obs.track_key()
        tr = self._tracks.get(key)
        if tr is None:
            tr = self._tracks[key] = _Track(cfg)
        t = obs.t_origin_us
        events: list = []
        prev_obs_id = tr.last_obs_id

        if obs.status == "no_subject":
            events += self._close_open(tr, key, obs, "subject_lost", t, from_obs=True)
            for a in tr.arms.values():
                a.reset(False)
                a.last_valid_us = None
            tr.window.clear()
            tr.last_obs_id = obs.obs_id
            dead = SideMetrics(False, "no_subject", None, "unknown", None, "idle")
            return ArmMetrics(t, obs.obs_id, None, "no_subject", dead, dead, None), events

        joints = obs.joints()
        asp = obs.aspect

        def pos(name):
            j = joints.get(name)
            if j is None or not j.visible or j.q < cfg.min_quality:
                return None
            return (j.x * asp, j.y)

        ls, rs = pos("left_shoulder"), pos("right_shoulder")
        scale, scale_reason = None, ""
        if ls is None or rs is None:
            scale_reason = "shoulder_missing"
        else:
            d = math.hypot(ls[0] - rs[0], ls[1] - rs[1])
            if d < cfg.min_scale:
                scale_reason = "scale_unreliable"
            else:
                scale = d

        # velocidades por articulación respecto de la muestra anterior utilizable
        cur = {n: pos(n) for n in MOTION_JOINTS}
        speeds: dict = {}
        if tr.window and scale is not None:
            pt, ppos = tr.window[-1]
            dt = t - pt
            if 0 < dt <= cfg.max_gap_us:
                for n, p in cur.items():
                    q = ppos.get(n)
                    if p is not None and q is not None:
                        speeds[n] = math.hypot(p[0] - q[0], p[1] - q[1]) / scale / (dt / 1e6)
        tr.window.append((t, cur))
        while tr.window and t - tr.window[0][0] > cfg.window_us:
            tr.window.popleft()

        side_metrics = {}
        closes: list = []
        for s in SIDES:
            arm = tr.arms[s]
            wrist = cur[f"{s}_wrist"]
            sh = ls if s == "left" else rs
            # hueco: demasiado tiempo sin muestra utilizable de este lado
            if arm.last_valid_us is not None and t - arm.last_valid_us > cfg.max_gap_us:
                closes += self._interrupt(arm, tr, key, obs, s, "signal_lost", t)
            usable = wrist is not None and sh is not None and scale is not None
            reason = ""
            if not usable:
                reason = ("wrist_missing" if wrist is None else scale_reason or "shoulder_missing")
            h = None
            cls = "unknown"
            if usable:
                h = (sh[1] - wrist[1]) / scale
                m_in, m_out = cfg.margin_in_rel, cfg.margin_out_rel
                cls = "raised" if h >= m_in else ("lowered" if h <= -m_out else "neutral")
                closes += self._step(arm, tr, key, obs, s, cls, t, prev_obs_id)
                arm.last_valid_us, arm.last_valid_obs = t, obs.obs_id
            else:
                if arm.phase == "rising":
                    arm.reset(False)
                elif arm.phase == "lowering":
                    arm.phase, arm.since, arm.end_candidate_obs = "raised", None, None
                elif arm.phase == "idle":
                    arm.known_baseline = False
            side_metrics[s] = SideMetrics(usable, reason, h, cls, speeds.get(f"{s}_wrist"), arm.phase)

        events += closes
        events += self._combine(tr, key, obs, closes, t)
        tr.last_obs_id = obs.obs_id
        usable_speeds = [v for v in speeds.values()]
        metrics = ArmMetrics(t, obs.obs_id, scale, scale_reason, side_metrics["left"], side_metrics["right"],
                             max(usable_speeds) if usable_speeds else None, speeds)
        if not self.episodes:
            events = []
        return metrics, events

    # ------------------------------------------------------------------ máquina de estados
    def _step(self, arm: _Arm, tr, key, obs, s, cls, t, prev_obs_id) -> list:
        cfg, out = self.cfg, []
        if arm.phase == "idle":
            if cls == "raised":
                arm.phase, arm.since, arm.start_us = "rising", t, t
                arm.start_observed = arm.known_baseline
                arm.refs = {"prev": prev_obs_id if arm.known_baseline else None, "start": obs.obs_id}
                if t - arm.since >= cfg.min_raise_us:
                    out += self._confirm(arm, key, obs, s, t)
            else:
                arm.known_baseline = True
        elif arm.phase == "rising":
            if cls == "raised":
                if t - arm.since >= cfg.min_raise_us:
                    out += self._confirm(arm, key, obs, s, t)
            else:
                arm.reset(True)
        elif arm.phase == "raised":
            if cls == "lowered":
                arm.phase, arm.since, arm.end_candidate_obs = "lowering", t, obs.obs_id
                if t - arm.since >= cfg.min_lower_us:
                    out += self._close(arm, key, obs, s, t)
        elif arm.phase == "lowering":
            if cls == "lowered":
                if t - arm.since >= cfg.min_lower_us:
                    out += self._close(arm, key, obs, s, t)
            else:
                arm.phase, arm.since, arm.end_candidate_obs = "raised", None, None
        return out

    def _confirm(self, arm, key, obs, s, t) -> list:
        arm.phase, arm.confirmed = "raised", True
        arm.refs["confirm"] = obs.obs_id
        arm.since = None
        ev = self._event(key, obs.clock, "arm.raised", "confirmed", t, arm.start_us, None, t,
                         arm.start_observed, False, None, s, dict(arm.refs))
        return [ev]

    def _close(self, arm, key, obs, s, t) -> list:
        end_us = arm.since
        refs = dict(arm.refs)
        refs.update({"end": arm.end_candidate_obs, "close": obs.obs_id})
        ev = self._event(key, obs.clock, "arm.raised", "closed", t, arm.start_us, end_us, end_us,
                         arm.start_observed, True, "released", s, refs)
        arm.reset(True)
        return [ev]

    def _interrupt(self, arm, tr, key, obs, s, reason, now) -> list:
        out = []
        if arm.confirmed:
            refs = dict(arm.refs)
            refs.update({"last_observed": arm.last_valid_obs, "close": obs.obs_id})
            out.append(self._event(key, obs.clock, "arm.raised", "closed", now, arm.start_us, None,
                                   arm.last_valid_us, arm.start_observed, False, reason, s, refs))
        arm.reset(False)
        arm.last_valid_us = None
        return out

    def _close_open(self, tr, key, obs, reason, now, from_obs=False) -> list:
        out = []
        for s in SIDES:
            out += self._interrupt(tr.arms[s], tr, key, obs, s, reason, now)
        out += self._combine(tr, key, obs, out, now)
        return out

    def _combine(self, tr, key, obs, closes, t) -> list:
        out = []
        L, R = tr.arms["left"], tr.arms["right"]
        if tr.both is None and L.confirmed and R.confirmed:
            start = max(L.start_us, R.start_us)
            tr.both = {"start": start, "start_observed": L.start_observed and R.start_observed,
                       "refs": {"left": L.refs.get("confirm"), "right": R.refs.get("confirm")}}
            out.append(self._event(key, obs.clock, "arms.raised_both", "confirmed", t, start, None, t,
                                   tr.both["start_observed"], False, None, "both", dict(tr.both["refs"])))
        elif tr.both is not None:
            arm_closes = [e for e in closes if e.type == "arm.raised" and e.phase == "closed"]
            if arm_closes:
                first = min(arm_closes, key=lambda e: (e.end_us is None, e.end_us or 0))
                out.append(self._event(key, obs.clock, "arms.raised_both", "closed", t, tr.both["start"],
                                       first.end_us, first.last_observed_us, tr.both["start_observed"],
                                       first.end_observed, first.closure_reason, "both",
                                       {**tr.both["refs"], "close": obs.obs_id}))
                tr.both = None
        return out

    # ------------------------------------------------------------------ reloj sin muestra
    def tick(self, now_us: int, clock: str) -> list:
        """El tiempo avanzó sin muestras: cierra como interrumpidos los episodios sin señal."""
        out = []
        pseudo = _PseudoObs(clock, None)
        for key, tr in self._tracks.items():
            closes = []
            for s in SIDES:
                arm = tr.arms[s]
                if arm.last_valid_us is not None and now_us - arm.last_valid_us > self.cfg.max_gap_us:
                    closes += self._interrupt(arm, tr, key, pseudo, s, "signal_lost", now_us)
            out += closes
            out += self._combine(tr, key, pseudo, closes, now_us)
        return out if self.episodes else []

    def finish(self, now_us: int, clock: str, reason: str = "stream_end") -> list:
        """Cierre de flujo: intervalos abiertos quedan marcados como incompletos."""
        out = []
        pseudo = _PseudoObs(clock, None)
        for key, tr in self._tracks.items():
            out += self._close_open(tr, key, pseudo, reason, now_us)
        return out if self.episodes else []


@dataclass(frozen=True)
class _PseudoObs:
    clock: str
    obs_id: Optional[str]


def summarize_gestures(events) -> list:
    """Salida combinada de episodios: izquierdo, derecho o bilateral, cada uno UNA vez.

    Un episodio por brazo que se solapa con un episodio bilateral queda absorbido por él: sus
    transiciones de inicio y final no cuentan como gestos independientes.
    """
    eps: dict = {}
    for e in events:
        if e.type not in ("arm.raised", "arms.raised_both"):
            continue
        d = eps.setdefault(e.event_id, {"event_id": e.event_id, "type": e.type, "side": e.attrs.get("side"),
                                       "track": (e.session_id, e.source_id, e.generation, e.track_id),
                                       "start_us": e.start_us})
        if e.phase == "confirmed":
            d["confirmed_at_us"] = e.at_us
        else:
            d.update(end_us=e.end_us, closed_at_us=e.at_us, closure_reason=e.closure_reason,
                     end_observed=e.end_observed)
        d.setdefault("end_us", None)
        d["start_observed"] = e.start_observed
    both = [d for d in eps.values() if d["type"] == "arms.raised_both"]
    out = list(both)
    for d in eps.values():
        if d["type"] != "arm.raised":
            continue
        absorbed = any(b["track"] == d["track"] and _overlap(d, b) for b in both)
        if not absorbed:
            out.append(d)
    return sorted(out, key=lambda d: (d["start_us"] if d["start_us"] is not None else -1, d["event_id"]))


def _overlap(a, b) -> bool:
    INF = float("inf")
    a0, a1 = a["start_us"], a["end_us"] if a.get("end_us") is not None else INF
    b0, b1 = b["start_us"], b["end_us"] if b.get("end_us") is not None else INF
    return a0 < b1 and b0 < a1
