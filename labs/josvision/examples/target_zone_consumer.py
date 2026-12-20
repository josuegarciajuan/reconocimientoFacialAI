"""TERCER CONSUMIDOR (LAB00.6): diana rectangular con tiempo de permanencia.

Usa SOLO la API pública de ``josvision`` (ni una línea de ``josvision_lab`` ni del repo anfitrión).
Política (es del consumidor, no del núcleo):
  * dentro  = muñeca visible, calidad >= 0.5, estado "ok" y dentro del rectángulo (bordes incluidos);
  * se activa en la primera muestra con permanencia continua >= 500 ms;
  * cualquier muestra no-dentro (fuera, oculta, calidad baja) o aviso de degradación reinicia el contador;
  * se REARMA solo tras observar la muñeca visible FUERA del rectángulo (una pérdida no rearma).

Uso:  python target_zone_consumer.py --run-dir <ejecución grabada> [--rect x0 y0 x1 y1] [--side right]
"""
from __future__ import annotations

import argparse
import json
import sys

from josvision import (Consumer, RunReplaySource, Session, SessionConfig, VirtualClock)


class TargetZoneConsumer(Consumer):
    needs = ("observations",)

    def __init__(self, rect=(0.60, 0.30, 0.80, 0.50), side="right", dwell_us=500_000, min_q=0.5,
                 name="target"):
        self.name, self.rect, self.side, self.dwell_us, self.min_q = name, rect, side, dwell_us, min_q
        self._since = None
        self._armed = True
        self.activations: list = []
        self.resets: list = []

    def _reset(self, t, why):
        if self._since is not None:
            self.resets.append([t, why])
        self._since = None

    def on_sample(self, obs, ctx):
        t = obs.t_origin_us
        j = obs.joints().get(f"{self.side}_wrist")
        if obs.status != "ok" or j is None or not j.visible or j.q < self.min_q:
            return self._reset(t, "no_usable_wrist")
        x0, y0, x1, y1 = self.rect
        inside = x0 <= j.x <= x1 and y0 <= j.y <= y1
        if not inside:
            self._reset(t, "left_zone")
            self._armed = True
            return
        if self._since is None:
            self._since = t
        if self._armed and t - self._since >= self.dwell_us:
            self.activations.append({"t_us": t, "since_us": self._since, "obs_id": obs.obs_id})
            self._armed = False

    def on_degraded(self, notice):
        if notice.reason in ("expired", "stale_on_arrival", "seq_gap"):
            self._reset(notice.at_us, notice.reason)

    def result(self):
        return {"consumer": self.name, "rect": list(self.rect), "dwell_us": self.dwell_us,
                "activations": self.activations, "resets": self.resets}


def evaluate_run(run_dir: str, rect=(0.60, 0.30, 0.80, 0.50), side="right") -> dict:
    src = RunReplaySource(run_dir)               # reproduce las observaciones guardadas: sin proveedor
    cons = TargetZoneConsumer(rect=tuple(rect), side=side)
    s = Session(SessionConfig(session_id="target-demo", profile="lab.minimal", capabilities=("observations",)),
                VirtualClock(src.reader.manifest["clock"]))
    res = s.add_consumer(cons)
    assert res.available, res
    s.run(src)
    return cons.result()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--rect", nargs=4, type=float, default=[0.60, 0.30, 0.80, 0.50])
    ap.add_argument("--side", default="right", choices=["left", "right"])
    a = ap.parse_args(argv)
    import josvision
    out = evaluate_run(a.run_dir, a.rect, a.side)
    out["josvision_imported_from"] = josvision.__file__
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
