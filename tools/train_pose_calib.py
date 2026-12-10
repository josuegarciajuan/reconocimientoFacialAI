#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entrena la calibración por POSE y CALIDAD desde un snapshot etiquetado.

Entrada: `rows_sim.pkl` (lista de dicts con `label`, `persona`, `e`, `yaw`,
`pitch`, `side`, `sharp`, `cam`). Construye pares:
  - positivos: misma etiqueta (misma persona);
  - negativos: etiquetas distintas.
La etiqueta del modelo es "mismo individuo"; las features son el coseno del
par y la pose/calidad del query.

Validación group-aware por CÁMARA (leave-one-camera-out): se entrena sin una
cámara y se mide AUC en ella. Sustituye al "shadow" del plan: el modelo se
activa solo si la validación es buena.

Uso:
    python tools/train_pose_calib.py \
        --rows /tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl \
        --out deploy/models/pose_calib.json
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

from motor.core.calibration_pose import PoseCalibrator, feature_vector  # noqa: E402


def _pairs(rows, n=20000, seed=0):
    rng = np.random.RandomState(seed)
    X, y, groups = [], [], []
    labels = [str(r.get("label")) for r in rows]
    for _ in range(n):
        i, j = rng.randint(0, len(rows), 2)
        if i == j:
            continue
        a, b = rows[i], rows[j]
        cos = float(np.dot(np.asarray(a["e"], dtype=np.float32),
                           np.asarray(b["e"], dtype=np.float32)))
        dv = abs(float(a.get("yaw") or 0.0) - float(b.get("yaw") or 0.0))
        X.append(feature_vector(
            cos, yaw=float(a.get("yaw") or 0.0),
            pitch=float(a.get("pitch") or 0.0),
            side=float(a.get("side") or 0.0),
            sharpness=float(a.get("sharp") or 0.0),
            n_templates=1, delta_yaw=dv, camera=str(a.get("cam") or "")))
        y.append(1 if labels[i] == labels[j] else 0)
        groups.append(str(a.get("cam") or ""))
    return np.asarray(X), np.asarray(y), np.asarray(groups)


def _auc(scores, y):
    scores = np.asarray(scores, dtype=float)
    y = np.asarray(y, dtype=int)
    order = np.argsort(scores)
    ranks = np.empty(len(scores), dtype=float)
    ranks[order] = np.arange(1, len(scores) + 1)
    pos = ranks[y == 1].sum()
    n_pos = int((y == 1).sum())
    n_neg = int((y == 0).sum())
    if n_pos == 0 or n_neg == 0:
        return 0.5
    return float((pos - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def _ece(proba, y, bins=10):
    proba = np.asarray(proba, dtype=float)
    y = np.asarray(y, dtype=float)
    edges = np.linspace(0.0, 1.0, bins + 1)
    ece = 0.0
    for k in range(bins):
        m = (proba >= edges[k]) & (proba < edges[k + 1])
        if not m.any():
            continue
        ece += abs(proba[m].mean() - y[m].mean()) * m.mean()
    return float(ece)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Entrena calibración por pose")
    ap.add_argument("--rows", default="/tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl")
    ap.add_argument("--out", default="deploy/models/pose_calib.json")
    ap.add_argument("--pairs", type=int, default=20000)
    ap.add_argument("--min-auc", type=float, default=0.80)
    args = ap.parse_args(argv)
    with open(args.rows, "rb") as fh:
        rows = pickle.load(fh)
    X, y, groups = _pairs(rows, n=args.pairs)
    print(f"pares={len(y)} positivos={int(y.sum())} cámaras={len(set(groups))}")

    # Leave-one-camera-out
    aucs, eces = [], []
    for cam in sorted(set(groups)):
        test = groups == cam
        if test.sum() < 20 or len(set(y[test])) < 2:
            continue
        model = PoseCalibrator().fit(X[~test], y[~test], epochs=400, lr=0.2)
        p = np.array([model.predict_proba(x) for x in X[test]])
        aucs.append(_auc(p, y[test]))
        eces.append(_ece(p, y[test]))
    report = {"auc_mean": float(np.mean(aucs)) if aucs else 0.0,
              "ece_mean": float(np.mean(eces)) if eces else 0.0,
              "folds": len(aucs)}
    print(report)
    if report["auc_mean"] < args.min_auc:
        print(f"ABORTADO: AUC media {report['auc_mean']:.3f} < {args.min_auc}")
        return 2

    model = PoseCalibrator().fit(X, y, epochs=400, lr=0.2)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    model.save(args.out)
    report["pairs"] = int(len(y))
    with open(args.out + ".report.json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    print(f"modelo guardado en {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
