"""LAB04.1 · Asociación de pistas por proximidad de caderas en dos carriles (sin identidad).

* Asociación óptima (permutaciones para ≤6 pistas; voraz si hay más) con umbral de salto.
* Duda explícita: si dos detecciones están dentro del margen de ambigüedad se crean pistas
  separadas con aviso; dos pistas existentes NUNCA se funden.
* Salida/entrada: una pista perdida se conserva hasta ``max_missing_us``; si reaparece
  cerca se recupera (se mide tiempo de recuperación); si no, se crea una pista nueva
  (fragmento).
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Iterable, Optional


@dataclass
class Track:
    id: str
    born_t_us: int
    last_t_us: int
    last_x: float
    last_y: float
    last_seen_t_us: int
    lane: Optional[str] = None
    missing: bool = False
    fragments: int = 0
    detections: int = 0


@dataclass
class TrackingResult:
    assignments: list = field(default_factory=list)     # (det_idx, track_id)
    new_tracks: list = field(default_factory=list)
    lost: list = field(default_factory=list)
    recovered: list = field(default_factory=list)
    ambiguous: list = field(default_factory=list)
    lane_changes: list = field(default_factory=list)
    frames: int = 0


def _best_assignment(cost: list) -> list:
    """Minimiza suma de costes; ``cost[i][j]`` = distancia detección i a pista j (o None)."""
    n = len(cost)
    m = len(cost[0]) if n else 0
    if n == 0 or m == 0:
        return []
    if max(n, m) > 6:
        used, out = set(), []
        pairs = sorted((c, i, j) for i, row in enumerate(cost)
                       for j, c in enumerate(row) if c is not None)
        for c, i, j in pairs:
            if i in used or j in used:
                continue
            used.add(i); used.add(j); out.append((i, j))
        return out
    best, best_cost = [], math.inf
    idx = list(range(m))
    # asignar cada detección a una pista distinta (o a None)
    choices = idx + [None] * max(0, n - m)
    seen = set()
    for perm in itertools.permutations(choices, n):
        if perm in seen:
            continue
        seen.add(perm)
        total, ok, pairs = 0.0, True, []
        used_j = set()
        for i, j in enumerate(perm):
            if j is None:
                continue
            if j in used_j:
                ok = False; break
            used_j.add(j)
            c = cost[i][j]
            if c is None:
                ok = False; break
            total += c
            pairs.append((i, j))
        if ok and total < best_cost:
            best, best_cost = pairs, total
    return best


class TwoLaneTracker:
    def __init__(self, *, aspect: float = 1.0, max_jump: float = 0.18,
                 ambiguity_margin: float = 0.04, max_missing_us: int = 500_000,
                 lane_center: float = 0.5):
        self.aspect = float(aspect)
        self.max_jump = float(max_jump)
        self.ambiguity_margin = float(ambiguity_margin)
        self.max_missing_us = int(max_missing_us)
        self.lane_center = float(lane_center)
        self.tracks: dict = {}
        self._next_id = 1
        self.result = TrackingResult()

    def _new_track(self, t, x, y):
        tid = f"t{self._next_id}"
        self._next_id += 1
        lane = "lane_A" if x < self.lane_center else "lane_B"
        self.tracks[tid] = Track(tid, t, t, x, y, t, lane=lane, detections=1)
        return self.tracks[tid]

    def _lane(self, x):
        return "lane_A" if x < self.lane_center else "lane_B"

    def step(self, t_us: int, detections: Iterable) -> dict:
        """``detections``: iterable de ``(x_norm, y_norm)`` o dicts con ``x``/``y``/``q``."""
        dets = []
        for d in detections:
            if isinstance(d, dict):
                if d.get("q", 1.0) < 0.5:
                    continue
                dets.append((float(d["x"]) * self.aspect, float(d["y"])))
            else:
                x, y = d[0], d[1]
                dets.append((float(x) * self.aspect, float(y)))
        self.result.frames += 1
        step_out = {"assignments": [], "new_tracks": [], "lost": [], "recovered": [],
                    "ambiguous": [], "lane_changes": []}
        # pistas activas (no perdidas demasiado tiempo)
        active = [tr for tr in self.tracks.values() if not tr.missing]
        lost_tracks = [tr for tr in self.tracks.values() if tr.missing]
        # ambigüedad entre detecciones: demasiado juntas => no asociar a pistas existentes
        ambiguous_dets = set()
        for i in range(len(dets)):
            for j in range(i + 1, len(dets)):
                if math.hypot(dets[i][0] - dets[j][0], dets[i][1] - dets[j][1]) < self.ambiguity_margin:
                    ambiguous_dets.add(i); ambiguous_dets.add(j)
        cost = []
        for (dx, dy) in dets:
            row = []
            for tr in active:
                c = math.hypot(dx - tr.last_x, dy - tr.last_y)
                row.append(c if c <= self.max_jump else None)
            cost.append(row)
        pairs = _best_assignment(cost)
        assigned_dets = set()
        for di, tj in pairs:
            if di in ambiguous_dets:
                continue
            tr = active[tj]
            dx, dy = dets[di]
            assigned_dets.add(di)
            tr.last_x, tr.last_y = dx, dy
            tr.last_t_us = tr.last_seen_t_us = t_us
            tr.missing = False
            tr.detections += 1
            new_lane = self._lane(dx)
            if new_lane != tr.lane:
                self.result.lane_changes.append({"t_us": t_us, "track_id": tr.id,
                                                 "from": tr.lane, "to": new_lane})
                step_out["lane_changes"].append(self.result.lane_changes[-1])
                tr.lane = new_lane
            step_out["assignments"].append((di, tr.id))
            self.result.assignments.append((t_us, di, tr.id))
        # detecciones ambiguas: pistas separadas con aviso (nunca se funden)
        for di in sorted(ambiguous_dets):
            dx, dy = dets[di]
            tr = self._new_track(t_us, dx, dy)
            step_out["new_tracks"].append(tr.id)
            step_out["ambiguous"].append(di)
            self.result.new_tracks.append(tr.id)
            self.result.ambiguous.append({"t_us": t_us, "det_idx": di, "new_track": tr.id})
            assigned_dets.add(di)
        # detecciones sin asociar -> pista nueva; puede recuperar una pista perdida cercana
        for di, (dx, dy) in enumerate(dets):
            if di in assigned_dets:
                continue
            recovered = None
            for tr in lost_tracks:
                if tr.missing and math.hypot(dx - tr.last_x, dy - tr.last_y) <= self.max_jump:
                    recovered = tr
                    break
            if recovered is not None:
                recovered.missing = False
                recovered.last_x, recovered.last_y = dx, dy
                recovered.last_t_us = recovered.last_seen_t_us = t_us
                recovered.detections += 1
                step_out["recovered"].append({"track_id": recovered.id,
                                              "recovery_us": t_us - recovered.born_t_us})
                step_out["assignments"].append((di, recovered.id))
                self.result.recovered.append({"t_us": t_us, "track_id": recovered.id})
                continue
            tr = self._new_track(t_us, dx, dy)
            step_out["new_tracks"].append(tr.id)
            self.result.new_tracks.append(tr.id)
        # pistas activas sin detección este fotograma -> missing (pérdida eventual)
        seen_now = {tid for _, tid in step_out["assignments"]}
        for tr in list(self.tracks.values()):
            if tr.id not in seen_now and not tr.missing:
                tr.missing = True
                step_out["lost"].append(tr.id)
                self.result.lost.append({"t_us": t_us, "track_id": tr.id})
        # descartar pistas perdidas demasiado tiempo
        for tid, tr in list(self.tracks.items()):
            if tr.missing and t_us - tr.last_seen_t_us > self.max_missing_us:
                # se conserva la historia pero deja de poder recuperarse
                tr.missing = True
        return step_out

    def metrics(self) -> dict:
        """Fragmentos = pistas nuevas tras la primera por carril/escena; cambios de carril."""
        ids = list(self.tracks)
        return {"tracks": len(ids), "fragments": max(0, len(ids) - 2) if len(ids) > 2 else 0,
                "lane_changes": len(self.result.lane_changes),
                "recovered": len(self.result.recovered),
                "ambiguous": len(self.result.ambiguous),
                "lost_events": len(self.result.lost)}
