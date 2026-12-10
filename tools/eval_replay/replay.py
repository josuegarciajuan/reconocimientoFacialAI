#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Harness REPRODUCIBLE de replay (F0, 2026-12-10).

Reproduce los escenarios del estudio sobre un snapshot inmutable:

    S0 solo cara · S1 producción · S1b silueta forzada · S2 solo torso

y añade las políticas de la mejora (`birth_gate`, `deferred_merge`,
`projection`). No toca producción ni datos reales: solo lee el pickle de
filas (`rows_sim.pkl`) y escribe un JSON de métricas.

Formato del snapshot (`rows_sim.pkl`): lista de dicts con
`persona`, `label`, `ts`, `e` (embedding), `pose`, `sharp`, `torso`, `sil`.

Uso:
    python tools/eval_replay/replay.py \
        --snapshot /tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl \
        --policy production_actual --out /tmp/opencode/rf-eval/out.json

Salida (JSON):
    correct_face, correct_cascade, wrong, miss, ok_new, duplicates_born,
    infiltrates, pending_p95, birth_skipped, by_path, latency
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pickle
import sys
import time

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core.config import Config  # noqa: E402
from motor.core.birth_gate import birth_gate  # noqa: E402
from motor.core.matching import LayerScore  # noqa: E402
from motor.core.stream_cascade import StreamCascade  # noqa: E402

POLICIES = ("face_only", "production_actual", "silhouette_forced",
            "silhouette_off", "birth_gate", "deferred_merge", "projection")


class _Store:
    """Galería en memoria del replay (solo centroides de las filas vistas)."""

    def __init__(self):
        self.g: dict[str, list[dict]] = {}

    def persons(self):
        return list(self.g.keys())

    def person_appearance(self, cod):
        g = self.g.get(cod, [])
        return {"desc": [x["torso"] for x in g if x.get("torso") is not None],
                "ts": [x["ts"] for x in g]}

    def person(self, cod):
        return {"sil": [x["sil"] for x in self.g.get(cod, [])
                        if x.get("sil") is not None]}

    def person_encodings(self, cod):
        g = self.g.get(cod, [])
        if not g:
            return np.zeros((0, 0), dtype=np.float32)
        return np.stack([x["e"] for x in g])


def load_rows(path: str) -> list[dict]:
    with open(path, "rb") as fh:
        rows = pickle.load(fh)
    if not isinstance(rows, list):
        raise SystemExit(f"snapshot no válido: {path}")
    # Excluye copias exactas entre fichas distintas (filas contaminadas), igual
    # que el estudio original: no se pueden medir duplicados sobre ellas.
    E = np.array([r["e"] for r in rows])
    C = E @ E.T
    drop = {i for i in range(len(rows)) for j in range(len(rows))
            if i != j and rows[i]["persona"] != rows[j]["persona"]
            and C[i, j] > 0.999}
    clean = [r for i, r in enumerate(rows) if i not in drop]
    return clean


def _cfg_for(policy: str, cfgdir: str | None) -> Config:
    if cfgdir is None:
        # Snapshot del estudio: usa sus flags reales si están presentes.
        _default = "/tmp/opencode/an/cfgdir"
        cfgdir = _default if os.path.isdir(_default) else None
    cfg = Config.from_env(cfgdir) if cfgdir else Config()
    cfg.stream_cascade_birth = "active"
    if policy in ("face_only",):
        pass
    if policy == "silhouette_off":
        cfg.silueta_mode = "off"
        cfg.silueta_enabled = False
    if policy == "birth_gate":
        cfg.birth_gate = True
        cfg.birth_require_frontal = True
        cfg.birth_min_obs = 3
        cfg.birth_min_poses = 2
        cfg.birth_min_track_s = 3.0
    if policy == "deferred_merge":
        # El replay por filas no tiene fichas que fusionar; se aproxima con la
        # misión diferida activa + la puerta de nacimiento (el efecto real de
        # la cola se mide en el barrido, no aquí).
        cfg.combined_mode = "deferred"
        cfg.birth_gate = True
    if policy == "projection":
        # Sin modelo entrenado la proyección degrada al embedding crudo, que es
        # exactamente el camino de `production_actual`.
        cfg.projection = "active"
    return cfg


def run(rows: list[dict], policy: str, cfgdir: str | None = None,
        ) -> dict:
    if policy not in POLICIES:
        raise SystemExit(f"política desconocida: {policy}")
    cfg = _cfg_for(policy, cfgdir)
    store = _Store()
    now = [0.0]
    cascade = StreamCascade(store, cfg, "/tmp", clock=lambda: now[0])
    if policy == "silhouette_forced":
        orig = cascade._silueta_provider

        def _prov(q):
            inner = orig(q)

            def _f(cod):
                r = inner(cod)
                if not r.available:
                    return LayerScore(score=0.8, confidence=0.95, available=True)
                return r
            return _f
        cascade._silueta_provider = _prov
    labels_of = {r["persona"]: r["label"] for r in rows}
    res = collections.Counter()
    by_path = collections.Counter()
    wrong, miss = [], []
    pending_first: dict[str, float] = {}
    pending_delays: list[float] = []
    latencies: list[float] = []
    birth_skipped = 0

    for r in rows:
        F, L = r["persona"], r["label"]
        now[0] = float(r["ts"])
        t0 = time.perf_counter()
        scores = {}
        for G, g in store.g.items():
            c = np.mean([x["e"] for x in g], axis=0)
            n = float(np.linalg.norm(c))
            if n > 0:
                scores[G] = float((c / n) @ r["e"])
        same = [G for G in store.g if labels_of.get(G) == L]
        ideal_exists = bool(same)
        pick = None
        how = "none"
        if scores and policy != "face_only":
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            s1 = ranked[0][1]
            s2 = ranked[1][1] if len(ranked) > 1 else 0.0
            if s1 >= cfg.centroid_match_threshold and (s1 - s2) >= cfg.centroid_margin:
                pick, how = ranked[0][0], "face"
            else:
                b = cascade.birth_check(
                    scores=scores, pose_label=r.get("pose"),
                    sharpness=float(r.get("sharp") or 0.0),
                    torso_desc=r.get("torso"), silueta=r.get("sil"),
                    session_size=1)
                if b.get("person"):
                    pick, how = b["person"], "cascade"
        elif scores:
            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            s1 = ranked[0][1]
            s2 = ranked[1][1] if len(ranked) > 1 else 0.0
            if s1 >= cfg.centroid_match_threshold and (s1 - s2) >= cfg.centroid_margin:
                pick, how = ranked[0][0], "face"

        if pick is not None:
            if labels_of.get(pick) == L:
                res[f"ok_{how}"] += 1
                if F in pending_first:
                    pending_delays.append(now[0] - pending_first.pop(F))
            else:
                res[f"WRONG_{how}"] += 1
                wrong.append((r["label"], F, labels_of.get(pick), pick, how,
                              round(scores[pick], 2)))
        else:
            if policy == "birth_gate":
                # La puerta decide si el nacimiento se permite AHORA.
                g = birth_gate(observations=[_obs(r)], rep=_obs(r), cfg=cfg,
                               age_s=0.0, path="normal")
                if not g.allow:
                    # La puerta retrasa el alta, no la borra: para medir el
                    # resto de métricas la fila sigue en la galería del replay
                    # (el snapshot no puede simular la resolución de pendientes).
                    birth_skipped += 1
                    pending_first.setdefault(F, now[0])
                    by_path["birth_pending"] += 1
                    store.g.setdefault(F, []).append(r)
                    latencies.append(time.perf_counter() - t0)
                    continue
            if ideal_exists:
                res["miss_new"] += 1
                miss.append((L, F, F not in store.g))
                pending_first.setdefault(F, now[0])
            else:
                res["ok_new"] += 1
        by_path[how] += 1
        latencies.append(time.perf_counter() - t0)
        store.g.setdefault(F, []).append(r)

    duplicates_born = sum(1 for m in miss if m[2])
    infiltrates = sum(v for k, v in res.items() if k.startswith("WRONG_"))
    p95 = 0.0
    if pending_delays:
        p95 = float(np.percentile(pending_delays, 95))
    return {
        "policy": policy,
        "rows": len(rows),
        "correct_face": res.get("ok_face", 0),
        "correct_cascade": res.get("ok_cascade", 0),
        "wrong": infiltrates,
        "miss": res.get("miss_new", 0),
        "ok_new": res.get("ok_new", 0),
        "duplicates_born": duplicates_born,
        "infiltrates": infiltrates,
        "pending_p95": round(p95, 3),
        "birth_skipped": birth_skipped,
        "by_path": dict(by_path),
        "latency": {
            "n": len(latencies),
            "mean_ms": round(1000 * float(np.mean(latencies)), 3) if latencies else 0.0,
            "p95_ms": round(1000 * float(np.percentile(latencies, 95)), 3)
            if latencies else 0.0,
        },
        "wrong_detail": wrong[:20],
    }


class _Obs:
    """Observación mínima para la puerta (misma interfaz que Observation)."""

    __slots__ = ("embedding", "sharpness", "det_score", "face_side", "pose",
                 "ts", "key", "camera_id", "yaw", "pitch", "emb_norm",
                 "sharpness_norm", "torso", "sil", "bbox", "frame_w", "frame_h",
                 "crop")

    def __init__(self, r):
        self.embedding = r["e"]
        self.sharpness = float(r.get("sharp") or 0.0)
        self.det_score = 1.0
        self.face_side = 80.0
        self.pose = r.get("pose")
        self.ts = float(r.get("ts") or 0.0)
        self.key = ""
        self.camera_id = ""
        self.yaw = float(r.get("yaw") or 0.0)
        self.pitch = float(r.get("pitch") or 0.0)
        self.emb_norm = None
        self.sharpness_norm = None
        self.torso = r.get("torso")
        self.sil = r.get("sil")
        self.bbox = None
        self.frame_w = 0.0
        self.frame_h = 0.0
        self.crop = None

    def quality_rank(self):
        return (self.sharpness, self.det_score)


def _obs(r):
    return _Obs(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay reproducible del clasificador")
    ap.add_argument("--snapshot", default="/tmp/opencode/an/rows_sim.pkl")
    ap.add_argument("--cfgdir", default=None)
    ap.add_argument("--policy", default="production_actual", choices=POLICIES)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    rows = load_rows(args.snapshot)
    out = run(rows, args.policy, args.cfgdir)
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".",
                    exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
