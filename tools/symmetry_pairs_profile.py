#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Banco de pares de PERFIL para evaluar la simetría (V4.12, punto 1).

`tools/symmetry_pairs_auto.py` usa la galería tal cual, que es sobre todo
frontal/oblicua (AUC crudo 1.0000 en la primera medida). La simetría solo
puede mejorar donde el lado visible está ocluido (perfil). Esta herramienta
busca en las fotos de cada persona las que tienen la cara de perfil
(|yaw| >= --yaw-min) y construye pares etiquetados:

  - positivo: dos fotos de perfil de la MISMA persona
  - negativo: dos fotos de perfil de personas DISTINTAS

y ejecuta `tools/symmetry_eval.py` sobre ellos.

Uso:
    motor/venv/bin/python tools/symmetry_pairs_profile.py --ruta . --local 1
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


def _yaw_de_foto(path: str, det_size: int = 640):
    """|yaw| (grados) de la cara mayor de la foto, o None si no hay cara."""
    import cv2
    from motor.core.model import analyze
    img = cv2.imread(path)
    if img is None:
        return None, None
    try:
        faces = analyze(img, det_size=(det_size, det_size), min_score=0.5)
    except Exception:  # noqa: BLE001
        return None, None
    if not faces:
        return None, None

    def _area(f):
        b = f.bbox
        return max(0.0, float(b[2] - b[0])) * max(0.0, float(b[3] - b[1]))

    f = max(faces, key=_area)
    pose = getattr(f, "pose", None)
    try:
        yaw = float(pose[0]) if pose is not None else 0.0
    except (TypeError, ValueError, IndexError):
        yaw = 0.0
    return abs(yaw), float(f.det_score)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pares de perfil para simetría")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default="1")
    ap.add_argument("--max-per-person", type=int, default=8)
    ap.add_argument("--yaw-min", type=float, default=25.0)
    ap.add_argument("--max-pairs", type=int, default=150)
    ap.add_argument("--out", default="/tmp/opencode/sym_profile")
    args = ap.parse_args(argv)
    cfg = Config.from_env(args.ruta)
    store = FaceStore(os.path.join(
        args.ruta, "motor/bbdd_reconocimiento", str(args.local), "face_enc_v2"),
        max_per_person=cfg.max_encodings_per_person)

    perfil: dict[str, list[str]] = {}
    vistas = 0
    with_perfil = 0
    for cod in store.persons():
        try:
            photos = find_person_photos(args.ruta, str(args.local), cod,
                                        max_n=args.max_per_person)
        except Exception:  # noqa: BLE001
            photos = []
        buenas: list[str] = []
        for p in photos or []:
            if not p or not os.path.isfile(p):
                continue
            vistas += 1
            yaw, _sc = _yaw_de_foto(p)
            if yaw is not None and yaw >= args.yaw_min:
                buenas.append(p)
        if buenas:
            with_perfil += 1
        if len(buenas) >= 2:
            perfil[cod] = buenas
    print(f"personas en galería={len(store.persons())} fotos vistas={vistas} "
          f"con perfil={with_perfil} con >=2 de perfil={len(perfil)}")
    if len(perfil) < 2:
        print("No hay suficientes fotos de perfil (|yaw| >= "
              f"{args.yaw_min:g}°) para construir el banco.")
        return 0
    rng = random.Random(0)
    pos = []
    for cod, fotos in perfil.items():
        for a, b in zip(fotos, fotos[1:]):
            pos.append((a, b, 1))
            if len(pos) >= args.max_pairs:
                break
        if len(pos) >= args.max_pairs:
            break
    cods = list(perfil)
    neg = []
    for _ in range(max(args.max_pairs * 2, 20)):
        if len(cods) < 2:
            break
        a, b = rng.sample(cods, 2)
        neg.append((rng.choice(perfil[a]), rng.choice(perfil[b]), 0))
    rows = pos + neg[:max(args.max_pairs, len(pos))]
    os.makedirs(args.out, exist_ok=True)
    pairs = os.path.join(args.out, "pairs.tsv")
    with open(pairs, "w", encoding="utf-8") as fh:
        for a, b, y in rows:
            fh.write(f"{a}\t{b}\t{int(y)}\n")
    print(f"pares escritos: {len(rows)} (pos={len(pos)} neg={len(rows)-len(pos)}) "
          f"-> {pairs}")
    from tools.symmetry_eval import main as eval_main
    return eval_main(["--pairs", pairs])


if __name__ == "__main__":
    raise SystemExit(main())
