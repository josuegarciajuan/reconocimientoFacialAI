#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fusión manual y explícita de fichas duplicadas conocidas (punto 6).

Para los duplicados que la evidencia automática no puede resolver sola (solo
comparten coseno faible de cara, sin segunda señal), el operador confirma los
pares y esta herramienta los fusiona por la vía oficial y reversible:

  snapshot + journal (motor/backups/) -> BD (IdentityDB.fusionar, no borra)
  -> galería (store.merge_undoable) -> evidencia (ledger) -> carpetas

Usa exactamente `motor.consolidar_nacidos._merge_pair`, la misma ruta que la
consolidación automática, con `op="merge_manual"` para que quede auditado en el
journal y en `asignaciones_historial`.

Sin `--apply` es un dry-run: solo cuenta encodings y pases de evidencia y avisa
de pares imposibles. No escribe nada.

Uso
---
    python tools/merge_cases.py --local 1 --pair SRC DST [--pair SRC DST ...]
    python tools/merge_cases.py --local 1 --file pares.txt --apply
    # pares.txt: una línea por par "SRC DST" (códigos internos), # comenta

`SRC` es la ficha que desaparece (queda `fusionada`), `DST` la canónica. Ambos
son `cod_interno` (los códigos que usa la galería), no el id numérico del panel.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.config import Config  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402
from motor.consolidar_nacidos import (  # noqa: E402
    _evidence_persons,
    _merge_pair,
)


def _parse_pairs(args: argparse.Namespace) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for src, dst in args.pair or []:
        pairs.append((src, dst))
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            for line in fh:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) != 2:
                    raise SystemExit(f"línea inválida en {args.file}: {line!r}")
                pairs.append((parts[0], parts[1]))
    return pairs


def _counts(store: FaceStore, ruta: str, local_id: str, cod: str) -> tuple[int, int]:
    """(encodings en galería, pases de evidencia) de una ficha."""
    enc = store.person_encodings(cod)
    n_enc = len(enc) if enc is not None else 0
    ev = _evidence_persons(ruta, local_id).get(str(cod)) or []
    return n_enc, len(ev)


def _canonical(store: FaceStore, ruta: str, local_id: str,
               members: list[str]) -> str:
    """Canónica de un grupo: más encodings; luego más evidencia; luego la más
    antigua (added_at); desempate estable por código.

    Es la regla de `matching.canonical_member` con un desempate extra por
    evidencia para fichas sin galería (p.ej. Josue 33/34, ambas con 0
    encodings), donde `added_at` no existe.
    """
    def key(cod: str):
        p = store.person(cod) or {}
        encs = len(p.get("encodings") or [])
        _, n_ev = _counts(store, ruta, local_id, cod)
        added = p.get("added_at") or []
        first = min((float(t) for t in added), default=0.0)
        return (-encs, -n_ev, first, cod)
    return min(members, key=key)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fusión manual de duplicados conocidos")
    ap.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")),
        help="raíz del proyecto (default: raíz del repo)")
    ap.add_argument("--local", default="1", help="id de local/instancia")
    ap.add_argument("--pair", nargs=2, action="append", metavar=("SRC", "DST"),
                    help="par de cod_interno a fusionar (repetible)")
    ap.add_argument("--file", help="fichero con líneas 'SRC DST'")
    ap.add_argument("--group", nargs="+", action="append",
                    help="grupo de cod_interno; la canónica se elige sola")
    ap.add_argument("--apply", action="store_true",
                    help="aplica la fusión (sin esto es dry-run)")
    args = ap.parse_args(argv)

    cfg = Config.from_env(args.ruta)
    store = FaceStore(os.path.join(args.ruta, "motor/bbdd_reconocimiento",
                                   str(args.local), "face_enc_v2"),
                      max_per_person=cfg.max_encodings_per_person)
    pairs = _parse_pairs(args)
    for group in args.group or []:
        dst = _canonical(store, args.ruta, str(args.local), list(group))
        for src in group:
            if src != dst:
                pairs.append((src, dst))
    if not pairs:
        raise SystemExit("define al menos un --pair, --group o --file")
    known = set(store.persons())
    evidence = _evidence_persons(args.ruta, str(args.local))

    print(f"ruta={args.ruta} local={args.local} apply={args.apply}")
    print(f"identidades en galería={len(known)} evidencia={len(evidence)}")
    ok = 0
    skipped = 0
    for src, dst in pairs:
        src_enc, src_ev = _counts(store, args.ruta, str(args.local), src)
        dst_enc, dst_ev = _counts(store, args.ruta, str(args.local), dst)
        real_src = src in known or src in evidence
        real_dst = dst in known or dst in evidence
        if not real_src or not real_dst:
            print(f"  SKIP {src}->{dst}: ficha inexistente "
                  f"(src galería={src in known} evidencia={src in evidence}; "
                  f"dst galería={dst in known} evidencia={dst in evidence})")
            skipped += 1
            continue
        if not args.apply:
            print(f"  DRY  {src}->{dst}: src {src_enc} enc/{src_ev} pases · "
                  f"dst {dst_enc} enc/{dst_ev} pases")
            ok += 1
            continue
        if _merge_pair(args.ruta, str(args.local), store, src, dst,
                       op="merge_manual", cfg=cfg):
            ok += 1
        else:
            skipped += 1
    verb = "fusionado(s)" if args.apply else "listo(s) para fusionar"
    print(f"{ok} {verb}, {skipped} omitido(s)")
    return 0 if skipped == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
