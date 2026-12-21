#!/usr/bin/env python3
"""V4.8 C03 — Gestion segura y trazable de sidecars `.jpg.json` huerfanos.

Los sidecars antiguos de `motor/photo_evidence/<local>/<cam>/<corr>.jpg.json`
sin JPEG asociado NO se borran: se mueven a
`motor/photo_evidence_archive/<stamp>/...` con un `manifest.json` (ruta, bytes,
sha256, destino). Nunca toca JPEG reales, sidecars con pareja ni evidencias
referenciadas por `final_index.json`.

Uso:
    python3 -m motor.audit.archivar_sidecars_huerfanos --ruta .            # dry-run
    python3 -m motor.audit.archivar_sidecars_huerfanos --ruta . --aplicar  # archiva
    python3 -m motor.audit.archivar_sidecars_huerfanos --ruta . --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from motor.core import evidence_readback as er


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--aplicar", action="store_true",
                    help="mueve los huerfanos (sin esto solo cuenta)")
    ap.add_argument("--archive-root", default="")
    ap.add_argument("--stamp", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = er.archive_orphan_sidecars(
        args.ruta, apply=bool(args.aplicar),
        archive_root=(args.archive_root or None) or None,
        stamp=(args.stamp or None) or None)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False))
    else:
        modo = "ARCHIVADOS" if args.aplicar else "DETECTADOS (dry-run)"
        print(f"sidecars huerfanos {modo}: {rep['orphans']} "
              f"(movidos {rep['moved']}, bytes {rep['bytes']})")
        if args.aplicar and rep["moved"]:
            print(f"  archivo: {rep['archive_dir']}")
        if rep["errors"]:
            print(f"  errores: {len(rep['errors'])}", file=sys.stderr)
    return 0 if not rep["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
