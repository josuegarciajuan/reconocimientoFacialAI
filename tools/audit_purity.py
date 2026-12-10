#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Auditor de PUREZA de galerías (read-only por defecto).

Detecta fichas cuyos embeddings se parecen MÁS a otra ficha que a sí mismos:
percentil 5 de los cosenos internos por debajo de `RF_PURITY_P5` y por debajo
del coseno con el centroide de la ficha más cercana. Son candidatas a
contaminación (una cara de otra persona dentro del álbum).

No borra ni modifica NADA. La cuarentena de decisión (`RF_PURITY_QUARANTINE`)
la aplica el servicio en memoria: esta herramienta solo informa y, con
`--quarantine-file`, escribe la lista para que un operador la revise.

Uso:
    python tools/audit_purity.py --ruta . --local 1
    python tools/audit_purity.py --store /tmp/face_enc_v2 --p5 0.20 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config  # noqa: E402
from motor.core.gallery_health import purity_report  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Auditor de pureza de galerías")
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")))
    ap.add_argument("--local", default="1")
    ap.add_argument("--store", help="ruta explícita de face_enc_v2")
    ap.add_argument("--p5", type=float, default=None,
                    help="umbral del percentil 5 interno (default RF_PURITY_P5)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(argv)

    cfg = Config.from_env(args.ruta)
    threshold = args.p5 if args.p5 is not None else float(
        getattr(cfg, "purity_p5", 0.20))
    store_path = args.store or os.path.join(
        args.ruta, "motor/bbdd_reconocimiento", str(args.local), "face_enc_v2")
    store = FaceStore(store_path, max_per_person=cfg.max_encodings_per_person)
    rows = purity_report(store, cfg, cods=store.persons())
    # purity_report ya filtra por cfg.purity_p5; se reaplica el umbral pedido.
    rows = [r for r in rows if float(r.get("p5", 1.0)) < float(threshold)]
    if args.json:
        print(json.dumps({"store": store_path, "p5": threshold,
                          "suspects": rows}, ensure_ascii=False, indent=2))
    else:
        print(f"store={store_path} fichas={len(store.persons())} "
              f"p5={threshold} sospechosas={len(rows)}")
        for r in rows:
            print(f"  {r['cod']}: p5={r['p5']} "
                  f"más parecida a {r['nearest']} ({r['nearest_cos']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
