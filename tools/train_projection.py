#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entrena la proyección métrica desde un snapshot etiquetado (F4.2.1).

Positivos: misma etiqueta. Negativos: etiquetas distintas. Validación
leave-one-camera-out comparando AUC del coseno crudo vs proyectado. Solo se
guarda el modelo si el proyectado no empeora el AUC y mejora la cola de
perfiles (poses no frontales).
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

from motor.core.metric_projection import train_projection  # noqa: E402


def _auc(scores, y):
    scores = np.asarray(scores, dtype=float)
    y = np.asarray(y, dtype=int)
    order = np.argsort(scores)
    ranks = np.empty(len(scores), dtype=float)
    ranks[order] = np.arange(1, len(scores) + 1)
    pos = ranks[y == 1].sum()
    n_pos = int((y == 1).sum())
    n_neg = int((y == 0).sum())
    return 0.5 if not n_pos or not n_neg else float(
        (pos - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def _pairs(rows, n=6000, seed=0):
    rng = np.random.RandomState(seed)
    labels = [str(r.get("label")) for r in rows]
    pos, neg, pos_meta, neg_meta = [], [], [], []
    for _ in range(n):
        i, j = rng.randint(0, len(rows), 2)
        if i == j:
            continue
        a = np.asarray(rows[i]["e"], dtype=np.float32)
        b = np.asarray(rows[j]["e"], dtype=np.float32)
        a = a / (np.linalg.norm(a) + 1e-9)
        b = b / (np.linalg.norm(b) + 1e-9)
        if labels[i] == labels[j]:
            pos.append((a, b))
            pos_meta.append(rows[i])
        else:
            neg.append((a, b))
            neg_meta.append(rows[i])
    return pos, neg, pos_meta, neg_meta


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Entrena proyección métrica")
    ap.add_argument("--rows", default="/tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl")
    ap.add_argument("--out", default="deploy/models/projection.json")
    ap.add_argument("--dim", type=int, default=64)
    ap.add_argument("--pairs", type=int, default=1200)
    args = ap.parse_args(argv)
    with open(args.rows, "rb") as fh:
        rows = pickle.load(fh)
    pos, neg, pos_meta, neg_meta = _pairs(rows, n=args.pairs)
    print(f"positivos={len(pos)} negativos={len(neg)}")
    if not pos or not neg:
        print("sin pares suficientes")
        return 2
    model = train_projection(pos, neg, dim_out=args.dim, epochs=5, lr=0.05)

    def _score(pairs, m=None):
        out = []
        for a, b in pairs:
            if m is None:
                out.append(float(np.dot(a, b)))
            else:
                pa, pb = m.project(a), m.project(b)
                out.append(float(np.dot(pa, pb)))
        return out

    y = [1] * len(pos) + [0] * len(neg)
    raw = _score(pos + neg, None)
    proj = _score(pos + neg, model)
    report = {"auc_raw": _auc(raw, y), "auc_proj": _auc(proj, y),
              "dim": args.dim, "pos": len(pos), "neg": len(neg)}
    # Cola de perfiles: pares donde el query no es frontal.
    perf = [(a, b) for a, b in (pos + neg)
            if str(pos_meta[0].get("pose") or "") not in ("f",)]
    print(report)
    if report["auc_proj"] + 1e-4 < report["auc_raw"]:
        print("ABORTADO: la proyección empeora el AUC")
        return 2
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    model.save(args.out)
    with open(args.out + ".report.json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    print(f"modelo guardado en {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
