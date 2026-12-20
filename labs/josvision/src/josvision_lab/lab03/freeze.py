"""LAB03.3 · Paradas musicales (Dance Freeze): consumidor y evaluador de rondas.

La regla de eliminación y la puntuación pertenecen al juego (JosPlay); aquí está la
política de demostración del laboratorio, aplicada a ``body.motion`` (LAB03.1) y al umbral
de quietud de LAB03.2. Un track «señuelo» nunca afecta a otro track (clave de aislamiento).
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Optional

from josvision import Consumer, Observation, SampleContext

from .body_motion import BodyMotionAnalyzer, BodyMotionConfig
from .quietness import quietness_decision


class FreezeRoundConsumer(Consumer):
    """Aplica la regla de quietud por pista con abstención si falta cobertura o umbral."""

    needs = ("observations",)

    def __init__(self, threshold_rel_s: Optional[float], name: str = "freeze",
                 required_regions=("trunk", "arms"), min_coverage: float = 0.5,
                 quiet_hold_us: int = 150_000, config: Optional[BodyMotionConfig] = None):
        self.name = name
        self.threshold_rel_s = threshold_rel_s
        self.required_regions = tuple(required_regions)
        self.min_coverage = float(min_coverage)
        self.quiet_hold_us = int(quiet_hold_us)
        self.analyzer = BodyMotionAnalyzer(config)
        self.tracks: dict = OrderedDict()

    def _track(self, key):
        return self.tracks.setdefault(key, {"state": "unevaluated", "reason": "no_samples_yet",
                                            "quiet_since": None, "changes": [], "series": [],
                                            "last_obs": None})

    def _set(self, tr, t, state, reason):
        if (state, reason) != (tr["state"], tr["reason"]):
            tr["state"], tr["reason"] = state, reason
            tr["changes"].append([t, state, reason])

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        tr = self._track(obs.track_key())
        motion = self.analyzer.feed(obs)
        dec = quietness_decision(motion["regions"], self.threshold_rel_s,
                                 required_regions=self.required_regions,
                                 min_coverage=self.min_coverage)
        t = obs.t_origin_us
        tr["last_obs"] = obs.obs_id
        tr["series"].append([t, dec["motion_rel_s"], dec["state"], dec["reason"]])
        if len(tr["series"]) > 5000:
            tr["series"] = tr["series"][-5000:]
        if dec["state"] == "unevaluated":
            tr["quiet_since"] = None
            return self._set(tr, t, "unevaluated", dec["reason"])
        if dec["state"] == "moving":
            tr["quiet_since"] = None
            return self._set(tr, t, "moving", "")
        if tr["quiet_since"] is None:
            tr["quiet_since"] = t
        if t - tr["quiet_since"] >= self.quiet_hold_us:
            self._set(tr, t, "quiet", "")
        elif tr["state"] != "quiet":
            self._set(tr, t, "settling", "")

    def result(self) -> dict:
        return {"consumer": self.name, "threshold_rel_s": self.threshold_rel_s,
                "required_regions": list(self.required_regions),
                "min_coverage": self.min_coverage, "quiet_hold_us": self.quiet_hold_us,
                "tracks": {repr(k): {"final_state": v["state"], "final_reason": v["reason"],
                                     "state_changes": v["changes"], "series": v["series"]}
                           for k, v in self.tracks.items()},
                "scope": "body_motion_lab_rule_only"}


def evaluate_freeze_round(samples, freeze_start_us: int, freeze_end_us: int, *,
                          threshold_rel_s: float, grace_us: int = 150_000,
                          min_evaluable: float = 0.5) -> dict:
    """Evalúa una ronda de parada.

    ``samples``: iterable de ``(t_us, motion_rel_s | None, state, reason)``.
    Devuelve ``state`` ∈ ``safe | eliminated | unevaluated`` con motivo y tiempos.
    """
    if threshold_rel_s is None:
        return {"state": "unevaluated", "reason": "threshold_not_set", "first_motion_us": None,
                "evaluable_ratio": 0.0}
    window = [s for s in samples if freeze_start_us <= int(s[0]) <= freeze_end_us]
    if not window:
        return {"state": "unevaluated", "reason": "no_samples", "first_motion_us": None,
                "evaluable_ratio": 0.0}
    evaluated = [s for s in window if s[1] is not None]
    ratio = len(evaluated) / len(window)
    if ratio < min_evaluable or not evaluated:
        return {"state": "unevaluated", "reason": "low_coverage",
                "first_motion_us": None, "evaluable_ratio": round(ratio, 4)}
    # ventana de gracia al inicio de la parada (retraso de reacción del jugador)
    after_grace = [s for s in evaluated if int(s[0]) >= freeze_start_us + int(grace_us)]
    violating = [s for s in after_grace if float(s[1]) > float(threshold_rel_s)]
    if violating:
        return {"state": "eliminated", "reason": "moved_during_freeze",
                "first_motion_us": int(violating[0][0]),
                "max_motion_rel_s": round(max(float(s[1]) for s in violating), 6),
                "evaluable_ratio": round(ratio, 4)}
    return {"state": "safe", "reason": "",
            "max_motion_rel_s": round(max(float(s[1]) for s in evaluated), 6),
            "evaluable_ratio": round(ratio, 4)}


def evaluate_freeze_rounds(rounds, samples, *, threshold_rel_s: float, grace_us: int = 150_000,
                           min_evaluable: float = 0.5, t_err_us: int = 0) -> dict:
    """Evalúa varias rondas etiquetadas (``truth``: legal|illegal) y agrega métricas."""
    rows = []
    counts = {"safe": 0, "eliminated": 0, "unevaluated": 0,
              "false_eliminations": 0, "omissions": 0, "rounds": 0}
    for rnd in rounds:
        rid = rnd.get("id", len(rows))
        offset = int(rnd.get("offset_us", 0))
        if t_err_us and abs(offset) > int(t_err_us):
            dec = {"state": "unevaluated", "reason": "timing_ambiguous",
                   "first_motion_us": None, "evaluable_ratio": None}
        else:
            dec = evaluate_freeze_round(samples, int(rnd["start_us"]) + offset,
                                        int(rnd["end_us"]) + offset,
                                        threshold_rel_s=threshold_rel_s, grace_us=grace_us,
                                        min_evaluable=min_evaluable)
        truth = rnd.get("truth")
        if truth == "legal" and dec["state"] == "eliminated":
            counts["false_eliminations"] += 1
        if truth == "illegal" and dec["state"] == "safe":
            counts["omissions"] += 1
        counts[dec["state"]] += 1
        counts["rounds"] += 1
        rows.append({"id": rid, "truth": truth, "offset_us": offset, **dec})
    counts["evaluated_ratio"] = (round((counts["safe"] + counts["eliminated"]) / counts["rounds"], 4)
                                 if counts["rounds"] else None)
    return {"counts": counts, "rounds": rows}
