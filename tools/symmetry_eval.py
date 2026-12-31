#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Evalúa la simetría de perfil (F4.2.2) sobre pares de imágenes etiquetados.

Formato del fichero de pares (TSV):  rutaA <TAB> rutaB <TAB> etiqueta
donde etiqueta = 1 (misma persona) o 0 (personas distintas).

Compara dos puntuaciones:
  - cruda: coseno de los embeddings de A y B;
  - simétrica: embedding de la variante simétrica (mitad visible reflejada).

Solo se recomienda `RF_SYMMETRY=aux` si la versión simétrica sube el AUC en
los pares de perfil sin empeorar los negativos. Requiere el modelo (InsightFace)
disponible; es un experimento offline, nunca inline.

Uso:
    motor/venv/bin/python tools/symmetry_eval.py --pairs pares.tsv
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

from motor.core import symmetry  # noqa: E402
from motor.core.embedder import Embedder  # noqa: E402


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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evalúa simetría de perfil")
    ap.add_argument("--pairs", required=True)
    ap.add_argument("--det-size", type=int, default=640)
    args = ap.parse_args(argv)
    import cv2
    emb = Embedder(det_size=args.det_size)
    rows = []
    with open(args.pairs, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            rows.append((parts[0], parts[1], int(parts[2])))
    if not rows:
        raise SystemExit("sin pares")
    raw, sym, y = [], [], []
    for a, b, label in rows:
        ia = cv2.imread(a)
        ib = cv2.imread(b)
        if ia is None or ib is None:
            continue
        ea, eb = emb.embed_best(ia), emb.embed_best(ib)
        if ea is None or eb is None:
            continue
        # V4.12: `or ea` con un ndarray lanza ValueError (truth value
        # ambiguo): el evaluador no podía ejecutarse tal cual.
        sa = symmetry.symmetry_embedding(
            lambda c: emb.embed_best(c), ia)
        sb = symmetry.symmetry_embedding(
            lambda c: emb.embed_best(c), ib)
        if sa is None:
            sa = ea
        if sb is None:
            sb = eb
        raw.append(float(np.dot(ea, eb)))
        sym.append(float(np.dot(sa, sb)))
        y.append(label)
    print(f"pares={len(y)}")
    print(f"AUC crudo={_auc(raw, y):.4f}  AUC simétrico={_auc(sym, y):.4f}")
    if _auc(sym, y) <= _auc(raw, y):
        print("NO mejora: mantener RF_SYMMETRY=off")
        return 0
    print("Mejora: valorar RF_SYMMETRY=aux (plantilla auxiliar, no autoridad)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
