"""Consumidores de demostración (fuera del núcleo). Cada uno posee su política y su umbral."""
from __future__ import annotations

from josvision import Consumer, Degradation, Observation, SampleContext


class PaddleConsumer(Consumer):
    """Pala virtual: altura normalizada de una muñeca -> posición de control en [0,1].

    Se SUSPENDE (no conserva el último valor) si falta el dato, la calidad es baja o llega un
    aviso de degradación/caducidad. La velocidad de la pala es otro experimento (LAB02.3).
    """

    needs = ("observations",)

    def __init__(self, side: str = "right", name: str = "paddle", min_q: float = 0.5):
        self.name, self.side, self.min_q = name, side, min_q
        self.state = "no_data"
        self.reason = "no_samples_yet"
        self.trajectory: list = []        # (t_us, posición)
        self.changes: list = []           # (t_us, estado, motivo)

    def _set(self, t, state, reason):
        if (state, reason) != (self.state, self.reason):
            self.state, self.reason = state, reason
            self.changes.append([t, state, reason])

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        j = obs.joints().get(f"{self.side}_wrist")
        if obs.status != "ok":
            return self._set(obs.t_origin_us, "suspended", obs.status)
        if j is None or not j.visible:
            return self._set(obs.t_origin_us, "suspended", "wrist_not_visible")
        if j.q < self.min_q:
            return self._set(obs.t_origin_us, "suspended", "low_quality")
        self._set(obs.t_origin_us, "active", "")
        self.trajectory.append([obs.t_origin_us, round(min(1.0, max(0.0, j.y)), 6)])

    def on_degraded(self, notice: Degradation) -> None:
        if notice.reason in ("expired", "stale_on_arrival", "seq_gap"):
            self._set(notice.at_us, "suspended", notice.reason)

    def result(self) -> dict:
        return {"consumer": self.name, "side": self.side, "final_state": self.state,
                "state_changes": self.changes, "trajectory": self.trajectory,
                "samples_used": len(self.trajectory)}


class StillnessConsumer(Consumer):
    """Quietud de brazos con política propia: umbral de velocidad relativa y tiempo mínimo.

    La quietud de brazos NO acredita inmovilidad corporal (solo se miden muñecas y codos).
    Sin escala fiable devuelve ``unevaluated`` con su motivo; nunca lo convierte en quietud.
    """

    needs = ("observations", "arm.metrics")

    def __init__(self, name: str = "stillness", speed_thr_rel_s: float = 0.15, min_still_us: int = 500_000):
        self.name, self.thr, self.min_still_us = name, speed_thr_rel_s, min_still_us
        self.state, self.reason = "unevaluated", "no_samples_yet"
        self._calm_since = None
        self.changes: list = []
        self.series: list = []            # (t_us, motion_rel_s | None)

    def _set(self, t, state, reason):
        if (state, reason) != (self.state, self.reason):
            self.state, self.reason = state, reason
            self.changes.append([t, state, reason])

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        a, t = ctx.arm, obs.t_origin_us
        if a is None or a.motion_rel_s is None:
            self._calm_since = None
            self.series.append([t, None])
            return self._set(t, "unevaluated", (a.scale_reason if a and a.scale_reason else "no_motion_estimate"))
        m = a.motion_rel_s
        self.series.append([t, round(m, 6)])
        if m > self.thr:
            self._calm_since = None
            return self._set(t, "moving", "")
        if self._calm_since is None:
            self._calm_since = t
        if t - self._calm_since >= self.min_still_us:
            self._set(t, "still", "")
        elif self.state != "still":
            self._set(t, "settling", "")

    def on_degraded(self, notice: Degradation) -> None:
        if notice.reason in ("expired", "stale_on_arrival"):
            self._calm_since = None
            self._set(notice.at_us, "unevaluated", notice.reason)

    def result(self) -> dict:
        return {"consumer": self.name, "final_state": self.state, "state_changes": self.changes,
                "series": self.series, "scope": "arms_only_not_body_stillness"}
