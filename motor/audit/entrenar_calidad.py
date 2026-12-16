#!/usr/bin/env python3
"""Entrena la calidad combinada `p_fiable` (spec 50, Fase 3).

Entrada: CSV etiquetado del banco (cabecera con al menos
`lado,nitidez,det_score,faceness,etiqueta`; etiqueta 1 = embedding fiable,
0 = no fiable). Salida: `motor/models/calidad_facial.json` con los
coeficientes de una regresión logística entrenada por descenso de gradiente
(puro Python, sin dependencias).

Uso:
    python -m motor.audit.entrenar_calidad --csv banco.csv \
        --out motor/models/calidad_facial.json [--epochs 400] [--lr 0.1]
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys


def _norm(v: float) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def cargar_csv(path: str) -> list[tuple[dict, int]]:
    filas = []
    with open(path, encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            try:
                feats = {
                    "lado": _norm((float(row.get("lado") or 0) - 16.0) / 32.0),
                    "nitidez": _norm((float(row.get("nitidez") or 0) - 15.0) / 105.0),
                    "det_score": _norm((float(row.get("det_score") or 0) - 0.5) / 0.45),
                    "faceness": _norm((float(row.get("faceness") or 0) - 12.0) / 16.0),
                }
                y = 1 if int(float(row.get("etiqueta") or 0)) >= 1 else 0
            except (TypeError, ValueError):
                continue
            filas.append((feats, y))
    return filas


def sigmoide(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def entrenar(filas, epochs: int = 400, lr: float = 0.1):
    claves = ["lado", "nitidez", "det_score", "faceness"]
    w = {k: 0.0 for k in claves}
    b = 0.0
    n = max(1, len(filas))
    for _ in range(max(1, int(epochs))):
        gw = {k: 0.0 for k in claves}
        gb = 0.0
        for feats, y in filas:
            p = sigmoide(b + sum(w[k] * feats[k] for k in claves))
            err = p - y
            for k in claves:
                gw[k] += err * feats[k]
            gb += err
        for k in claves:
            w[k] -= lr * gw[k] / n
        b -= lr * gb / n
    return {"version": 1, "bias": round(b, 6),
            "pesos": {k: round(v, 6) for k, v in w.items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--csv", required=True)
    ap.add_argument("--out", default="motor/models/calidad_facial.json")
    ap.add_argument("--epochs", type=int, default=400)
    ap.add_argument("--lr", type=float, default=0.1)
    ap.add_argument("--umbral", type=float, default=0.85)
    args = ap.parse_args(argv)
    filas = cargar_csv(args.csv)
    if not filas:
        print("error: CSV sin filas válidas", file=sys.stderr)
        return 2
    modelo = entrenar(filas, args.epochs, args.lr)
    modelo["umbral"] = float(args.umbral)
    modelo["n"] = len(filas)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(modelo, fh, ensure_ascii=False, indent=2)
    print(f"modelo escrito en {args.out} ({len(filas)} filas)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
