#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entrenamiento OFFLINE de la proyección métrica (F4.2.1).

Construye pares desde el ledger de evidencia:
  - positivos: misma persona, pistas distintas o frames distintos, Δt corto;
  - negativos: misma frame (event_id+frame_idx) con personas distintas y
    pares de personas distintas de la misma cámara/hora (hard negatives).

No escribe nada en producción: guarda el modelo en la ruta indicada (por
defecto /tmp/opencode/rf-eval/projection.json). Para activarlo:
    RF_PROJECTION=shadow|active  RF_PROJECTION_MODEL=<ruta>

Uso:
    python tools/metric_learn/train.py --ruta . --local 1 \
        --out /tmp/opencode/rf-eval/projection.json
"""
from __future__ import annotations

import argparse
import itertools
import os
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core.identity_evidence import EvidenceStore  # noqa: E402
from motor.core.metric_projection import train_projection  # noqa: E402


def _frame_key(row: dict) -> tuple:
    return (str(row.get("camera_id") or ""),
            str(row.get("event_id") or ""),)


def build_pairs(store: EvidenceStore, *, max_pairs: int = 20000,
                max_dt: float = 120.0):
    persons = store.persons()
    positives, negatives = [], []
    by_frame: dict[tuple, list[tuple[str, dict]]] = {}
    for cod, rows in persons.items():
        for r in rows:
            if getattr(r.get("embedding"), "size", 0) == 0:
                continue
            by_frame.setdefault(_frame_key(r), []).append((cod, r))
    # positivos: misma persona, frames distintos
    for cod, rows in persons.items():
        rows = [r for r in rows if getattr(r.get("embedding"), "size", 0)]
        for a, b in itertools.combinations(rows, 2):
            if _frame_key(a) == _frame_key(b):
                continue
            try:
                if abs(float(a.get("ts", 0)) - float(b.get("ts", 0))) > max_dt:
                    continue
            except (TypeError, ValueError):
                pass
            positives.append((a["embedding"], b["embedding"]))
            if len(positives) >= max_pairs:
                break
        if len(positives) >= max_pairs:
            break
    # negativos: misma frame, personas distintas (los más duros)
    for _key, items in by_frame.items():
        for (ca, a), (cb, b) in itertools.combinations(items, 2):
            if ca == cb:
                continue
            negatives.append((a["embedding"], b["embedding"]))
            if len(negatives) >= max_pairs:
                break
        if len(negatives) >= max_pairs:
            break
    return positives, negatives


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Entrena proyección métrica")
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..")))
    ap.add_argument("--local", default="1")
    ap.add_argument("--out", default="/tmp/opencode/rf-eval/projection.json")
    ap.add_argument("--dim", type=int, default=256)
    ap.add_argument("--epochs", type=int, default=200)
    args = ap.parse_args(argv)
    ev = EvidenceStore(args.ruta, int(args.local))
    pos, neg = build_pairs(ev)
    print(f"positivos={len(pos)} negativos={len(neg)}")
    if not pos:
        raise SystemExit("sin positivos: no se puede entrenar (¿ledger vacío?)")
    model = train_projection(pos, neg, dim_out=args.dim, epochs=args.epochs)
    model.save(args.out)
    print(f"modelo guardado en {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
