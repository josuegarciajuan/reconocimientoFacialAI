#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Migra a la galería los encodings de EVIDENCIA que pasan la admisión.

Tras el cambio de 2026-12-10, al fusionar dos fichas la evidencia de la fuente
se evalúa con la admisión y entra en la galería del destino. Pero las fusiones
ANTERIORES a ese cambio solo movieron la evidencia de dueño: sus encodings
siguen sin estar en `face_enc_v2`. Esta herramienta los admite para las fichas
que se le indiquen (o todas), con las mismas reglas que el stream.

Sin `--apply` es un dry-run: solo cuenta cuántos encodings entrarían.

Uso
---
    python tools/enrich_gallery.py --local 1 --cod COD --cod COD2
    python tools/enrich_gallery.py --local 1 --all --apply
    python tools/enrich_gallery.py --local 1 --group COD_A COD_B --apply
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402
from motor.consolidar_nacidos import (  # noqa: E402
    _enrich_gallery_from_evidence,
    _evidence_persons,
    _evidence_rows,
)


def _codes(args: argparse.Namespace, store: FaceStore, ruta: str,
           local: str) -> list[str]:
    codes: list[str] = []
    if args.cod:
        codes.extend(args.cod)
    for group in args.group or []:
        codes.extend(group)
    if args.all:
        ev = _evidence_persons(ruta, local)
        codes.extend(list(store.persons()) + list(ev.keys()))
    # únicos preservando orden
    seen: set[str] = set()
    out: list[str] = []
    for c in codes:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Admite evidencia en la galería")
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")))
    ap.add_argument("--local", default="1")
    ap.add_argument("--cod", action="append", help="cod_interno (repetible)")
    ap.add_argument("--group", nargs="+", action="append",
                    help="varios cod_interno")
    ap.add_argument("--all", action="store_true", help="todas las fichas")
    ap.add_argument("--apply", action="store_true",
                    help="aplica (sin esto es dry-run)")
    args = ap.parse_args(argv)

    cfg = Config.from_env(args.ruta)
    store = FaceStore(os.path.join(args.ruta, "motor/bbdd_reconocimiento",
                                   str(args.local), "face_enc_v2"),
                      max_per_person=cfg.max_encodings_per_person)
    codes = _codes(args, store, args.ruta, str(args.local))
    if not codes:
        raise SystemExit("indica --cod, --group o --all")

    print(f"ruta={args.ruta} local={args.local} apply={args.apply} "
          f"fichas={len(codes)}")
    total = 0
    for cod in codes:
        rows = _evidence_rows(args.ruta, str(args.local), cod)
        if not rows:
            continue
        before = store.person_encodings(cod)
        n_before = len(before) if before is not None else 0
        if not args.apply:
            # Simulación: no toca el store, así que no conocemos el número
            # exacto sin replicar la admisión; se informa del material.
            print(f"  DRY  {cod[:10]}… enc={n_before} evidencia={len(rows)}")
            continue
        added = _enrich_gallery_from_evidence(
            cfg, store, rows, cod,
            log=lambda m: print("   " + m))
        total += added
        after = store.person_encodings(cod)
        print(f"  {cod[:10]}… enc {n_before} -> "
              f"{len(after) if after is not None else 0} (+{added})")
    if args.apply:
        print(f"total encodings añadidos: {total}")
    else:
        print("dry-run: usa --apply para escribir la galería")
    return 0


if __name__ == "__main__":
    sys.exit(main())
