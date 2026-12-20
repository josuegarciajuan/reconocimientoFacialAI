"""LAB02.3 · Pala filtrada en el consumidor (extraído para uso desde ``live-run`` y la demo)."""
from __future__ import annotations

from josvision import Consumer, Degradation, Observation, SampleContext

from .filters import DirectFilter, EmaFilter, OneEuroFilter


def make_filter(name: str, *, alpha: float = 0.35, min_cutoff: float = 1.0, beta: float = 0.05,
                d_cutoff: float = 1.0):
    if name == "direct":
        return DirectFilter()
    if name == "ema":
        return EmaFilter(alpha)
    if name == "one_euro":
        return OneEuroFilter(min_cutoff, beta, d_cutoff)
    raise ValueError(f"filtro desconocido: {name}")


class FilteredPaddleConsumer(Consumer):
    """Pala filtrada en el consumidor; registro de entrada y salida con tiempos."""

    needs = ("observations",)

    def __init__(self, filt, side: str = "right", name: str = "paddle", min_q: float = 0.5):
        self.name, self.side, self.min_q = name, side, min_q
        self.filt = filt
        self.state = "no_data"
        self.reason = "no_samples_yet"
        self.paddle_pos = None
        self.changes: list = []
        self.records: list = []          # dicts: t_in_us, raw, filtered, state
        self.trajectory: list = []       # (t_us, filtered_y) solo cuando hay dato fiable

    def _set(self, t, state, reason):
        if (state, reason) != (self.state, self.reason):
            self.state, self.reason = state, reason
            self.changes.append([t, state, reason])

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        j = obs.joints().get(f"{self.side}_wrist")
        t = obs.t_origin_us
        if obs.status != "ok":
            self.paddle_pos = None
            self._set(t, "suspended", obs.status)
            self.records.append({"t_in_us": t, "raw": None, "filtered": None, "state": "suspended",
                                 "reason": obs.status})
            return
        if j is None or not j.visible:
            self.paddle_pos = None
            self._set(t, "suspended", "wrist_not_visible")
            self.records.append({"t_in_us": t, "raw": None, "filtered": None, "state": "suspended",
                                 "reason": "wrist_not_visible"})
            return
        if j.q < self.min_q:
            self.paddle_pos = None
            self._set(t, "suspended", "low_quality")
            self.records.append({"t_in_us": t, "raw": j.y, "filtered": None, "state": "suspended",
                                 "reason": "low_quality"})
            return
        raw = min(1.0, max(0.0, float(j.y)))
        y = self.filt.step(raw, t)
        y = min(1.0, max(0.0, float(y)))
        self.paddle_pos = y
        self._set(t, "active", "")
        self.records.append({"t_in_us": t, "raw": round(raw, 6), "filtered": round(y, 6),
                             "state": "active", "reason": ""})
        self.trajectory.append([t, round(y, 6)])

    def on_degraded(self, notice: Degradation) -> None:
        if notice.reason in ("expired", "stale_on_arrival", "seq_gap"):
            self.paddle_pos = None
            self._set(notice.at_us, "suspended", notice.reason)

    def result(self) -> dict:
        return {
            "consumer": self.name, "side": self.side, "filter": getattr(self.filt, "name", "unknown"),
            "final_state": self.state, "final_reason": self.reason,
            "state_changes": self.changes, "records": self.records,
            "samples_used": len(self.trajectory), "scope": "identity_free_paddle_only",
        }
