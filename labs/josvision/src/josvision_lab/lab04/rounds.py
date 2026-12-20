"""LAB04.4 · Rondas conocidas de «1, 2, 3, pared» con dos jugadores (política de juego demo).

Regla demo: durante «1, 2, 3» se avanza; en «pared» hay que parar. Moverse más allá de la
ventana de reacción tras la pared es infracción. Si los tiempos son ambiguos o falta
cobertura, la ronda queda «sin decisión» (nunca se sanciona a ciegas) y se indica la
recuperación. Un sistema que siempre se abstiene no aprueba (se informa la proporción).
"""
from __future__ import annotations

from typing import Optional

from josvision import Consumer, Observation, SampleContext

from ..lab03.body_motion import BodyMotionAnalyzer


class ParedRoundConsumer(Consumer):
    """Consumidor de la demo: mide movimiento por pista y aplica la regla en las señales."""

    needs = ("observations",)

    def __init__(self, stop_threshold_rel_s: float = 0.5, reaction_us: int = 150_000,
                 stop_window_us: int = 600_000, name: str = "pared"):
        self.name = name
        self.stop_threshold_rel_s = float(stop_threshold_rel_s)
        self.reaction_us = int(reaction_us)
        self.stop_window_us = int(stop_window_us)
        self.analyzer = BodyMotionAnalyzer()
        self.series: dict = {}          # track_key -> list[[t, motion_rel_s|None]]
        self.signals: dict = {}         # track_key -> {"go": t_go, "wall": t_wall}

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        key = obs.track_key()
        m = self.analyzer.feed(obs)
        motion = None
        usable = [r for r in ("trunk", "arms") if m["regions"].get(r, {}).get("usable")]
        if len(usable) >= 1:
            motion = max(float(m["regions"][r]["speed_rel_s"]) for r in usable)
        self.series.setdefault(key, []).append([obs.t_origin_us, motion])

    def signal(self, t_us: int, kind: str) -> None:
        """Registra una señal audible («go» o «wall») para todas las pistas conocidas."""
        for key in self.series:
            self.signals.setdefault(key, {})[kind] = int(t_us)

    def evaluate_track(self, key, *, t_err_us: int = 0, tolerance_err_us: int = 150_000) -> dict:
        sig = self.signals.get(key, {})
        if "wall" not in sig:
            return {"state": "no_decision", "reason": "no_wall_signal"}
        samples = self.series.get(key, [])
        wall = sig["wall"]
        window = [s for s in samples if wall + self.reaction_us < s[0] <= wall + self.reaction_us + self.stop_window_us]
        if not window:
            return {"state": "no_decision", "reason": "no_samples"}
        evaluated = [s for s in window if s[1] is not None]
        if len(evaluated) / len(window) < 0.5 or not evaluated:
            return {"state": "no_decision", "reason": "low_coverage"}
        if t_err_us > tolerance_err_us:
            return {"state": "no_decision", "reason": "timing_uncertain"}
        violating = [s for s in evaluated if s[1] > self.stop_threshold_rel_s]
        if violating:
            return {"state": "infraction", "reason": "moved_after_wall",
                    "first_motion_us": int(violating[0][0])}
        return {"state": "clean", "reason": ""}

    def result(self) -> dict:
        return {"consumer": self.name, "stop_threshold_rel_s": self.stop_threshold_rel_s,
                "reaction_us": self.reaction_us, "tracks": len(self.series),
                "scope": "pared_rule_lab_only"}


def evaluate_pared_round(samples, *, wall_us: int, go_start_us: Optional[int] = None,
                         stop_threshold_rel_s: float = 0.5, reaction_us: int = 150_000,
                         window_us: int = 600_000, t_err_us: int = 0,
                         tolerance_err_us: int = 150_000, min_evaluable: float = 0.5,
                         positions=None, goal_m: Optional[float] = None) -> dict:
    """Evalúa una ronda de un jugador.

    ``samples``: ``(t_us, motion_rel_s|None)``; ``positions`` opcional ``(t_us, x_m)`` para
    medir avance y error de meta (cm) si ``goal_m`` está definido.
    """
    if t_err_us > tolerance_err_us:
        return {"state": "no_decision", "reason": "timing_uncertain"}
    w0 = int(wall_us) + int(reaction_us)
    w1 = w0 + int(window_us)
    window = [s for s in samples if w0 < int(s[0]) <= w1]
    if not window:
        return {"state": "no_decision", "reason": "no_samples"}
    ev = [s for s in window if s[1] is not None]
    if not ev or len(ev) / len(window) < min_evaluable:
        return {"state": "no_decision", "reason": "low_coverage"}
    viol = [s for s in ev if float(s[1]) > float(stop_threshold_rel_s)]
    out = {"state": "infraction" if viol else "clean",
           "reason": "moved_after_wall" if viol else "",
           "first_motion_us": int(viol[0][0]) if viol else None,
           "evaluable_ratio": round(len(ev) / len(window), 4)}
    if positions:
        xs = [p for p in positions if go_start_us is not None and go_start_us <= p[0] <= wall_us]
        if len(xs) >= 2:
            out["advance_m"] = round(xs[-1][1] - xs[0][1], 4)
        if goal_m is not None and xs:
            out["goal_error_cm"] = round(abs(max(p[1] for p in xs) - goal_m) * 100.0, 2)
    return out


def evaluate_pared_rounds(rounds, *, stop_threshold_rel_s: float = 0.5, reaction_us: int = 150_000,
                          window_us: int = 600_000, tolerance_err_us: int = 150_000) -> dict:
    """Agrega rondas: cada una trae ``truth`` (legal|illegal) y ``players`` con sus muestras."""
    counts = {"clean": 0, "infraction": 0, "no_decision": 0, "false_sanctions": 0,
              "omissions": 0, "rounds": 0}
    rows = []
    for rnd in rounds:
        for player, data in rnd.get("players", {}).items():
            dec = evaluate_pared_round(
                data.get("samples", []), wall_us=int(rnd["wall_us"]),
                go_start_us=rnd.get("go_start_us"), stop_threshold_rel_s=stop_threshold_rel_s,
                reaction_us=reaction_us, window_us=window_us, t_err_us=int(rnd.get("t_err_us", 0)),
                tolerance_err_us=tolerance_err_us, positions=data.get("positions"),
                goal_m=data.get("goal_m") or rnd.get("goal_m"))
            truth = rnd.get("truth")
            if truth == "legal" and dec["state"] == "infraction":
                counts["false_sanctions"] += 1
            if truth == "illegal" and dec["state"] == "clean":
                counts["omissions"] += 1
            counts[dec["state"]] += 1
            counts["rounds"] += 1
            rows.append({"round": rnd.get("id"), "player": player, "truth": truth, **dec})
    counts["no_decision_ratio"] = (round(counts["no_decision"] / counts["rounds"], 4)
                                   if counts["rounds"] else None)
    return {"counts": counts, "rows": rows}
