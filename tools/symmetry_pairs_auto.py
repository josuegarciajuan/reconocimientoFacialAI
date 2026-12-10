#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Construye pares etiquetados desde la galería real y evalúa la simetría.

Para cada persona con al menos 2 fotos, toma dos imágenes (positivo). Los
negativos son pares de personas distintas. Así no hace falta un estudio
etiquetado: la propia galería (ya supervisada) sirve de verdad.

Uso:
    motor/venv/bin/python tools/symmetry_pairs_auto.py --ruta . --local 1
    # genera /tmp/opencode/sym_auto/pairs.tsv y ejecuta symmetry_eval
"""
from __future__ import annotations

import argparse
import os
import random
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402
from motor.core.photos import find_person_photos  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pares automáticos para simetría")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default="1")
    ap.add_argument("--max-pairs", type=int, default=200)
    ap.add_argument("--out", default="/tmp/opencode/sym_auto")
    args = ap.parse_args(argv)
    cfg = Config.from_env(args.ruta)
    store = FaceStore(os.path.join(
        args.ruta, "motor/bbdd_reconocimiento", str(args.local), "face_enc_v2"),
        max_per_person=cfg.max_encodings_per_person)
    people = []
    for cod in store.persons():
        try:
            photos = find_person_photos(args.ruta, str(args.local), cod, max_n=2)
        except Exception:  # noqa: BLE001
            photos = []
        photos = [p for p in (photos or []) if p and os.path.isfile(p)]
        if len(photos) >= 2:
            people.append((cod, photos[:2]))
    print(f"personas con >=2 fotos: {len(people)}")
    if len(people) < 2:
        print("No hay suficientes personas con 2 fotos todavía. "
              "Repite cuando haya más volumen.")
        return 0
    rng = random.Random(0)
    pos = []
    for cod, photos in people:
        pos.append((photos[0], photos[1], 1))
    neg = []
    for _ in range(max(args.max_pairs, len(pos)) * 2):
        a, b = rng.sample(range(len(people)), 2)
        neg.append((people[a][1][0], people[b][1][0], 0))
    rows = pos + neg[:max(args.max_pairs, len(pos))]
    os.makedirs(args.out, exist_ok=True)
    pairs = os.path.join(args.out, "pairs.tsv")
    with open(pairs, "w", encoding="utf-8") as fh:
        for a, b, y in rows:
            fh.write(f"{a}\t{b}\t{int(y)}\n")
    print(f"pares escritos: {len(rows)} -> {pairs}")
    from tools.symmetry_eval import main as eval_main
    return eval_main(["--pairs", pairs])


if __name__ == "__main__":
    raise SystemExit(main())
