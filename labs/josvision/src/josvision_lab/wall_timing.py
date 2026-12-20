"""Contrato de tiempo para «pared» (LAB00): política de CONSUMIDOR, no del núcleo.

Instante 0 = señal audible. Parámetros independientes: margen de reacción, error temporal y
caducidad. Tocar el límite impide sancionar. Edad == caducidad sigue siendo válida.
"""
from __future__ import annotations


def evaluate_wall_move(move_us: int, recv_us: int, *, err_us: int = 30_000, reaction_us: int = 150_000,
                       ttl_us: int = 300_000, tracking_reliable: bool = True, camera_calibrated: bool = True,
                       clocks_comparable: bool = True, movement_confirmed: bool = True) -> dict:
    out = {"move_us": move_us, "recv_us": recv_us, "age_us": None, "lower_us": move_us - err_us,
           "upper_us": move_us + err_us}
    if not clocks_comparable:
        return {**out, "verdict": "unevaluated", "reason": "clocks_incomparable"}
    age = recv_us - move_us
    out["age_us"] = age
    if not tracking_reliable:
        return {**out, "verdict": "unevaluated", "reason": "track_unreliable"}
    if not camera_calibrated:
        return {**out, "verdict": "unevaluated", "reason": "camera_moved_uncalibrated"}
    if age > ttl_us:
        return {**out, "verdict": "unevaluated", "reason": "expired"}
    if not movement_confirmed:
        return {**out, "verdict": "unevaluated", "reason": "movement_not_confirmed"}
    if out["upper_us"] < 0:
        return {**out, "verdict": "no_penalty", "reason": "before_signal"}
    if out["lower_us"] > reaction_us:
        return {**out, "verdict": "penalizable", "reason": "after_reaction_margin"}
    return {**out, "verdict": "no_penalty", "reason": "interval_touches_limit"}
