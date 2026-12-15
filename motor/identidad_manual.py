#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Correcciones manuales de identidad desde el panel — motor/identidad_manual.py

Expone las operaciones de `motor/core/manual_identity.py` como CLI JSON para
que el panel PHP (`admin/pages/visitantes/acciones_ajax.php`) las invoque:

    motor/identidad_manual.py unir     <local> <dst_id> <src_id> [--forzar]
    motor/identidad_manual.py mover    <local> <origen_id> <destino_id|0> <fotos_csv>
    motor/identidad_manual.py deshacer <local> <backup_dir_name>
    motor/identidad_manual.py encodings <local> <cod> [<cod> ...]

Siempre imprime UNA línea JSON en stdout ({ok, ...}); cualquier print de las
librerías se redirige a stderr para no contaminar la respuesta.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core import manual_identity as mi  # noqa: E402

DEFAULT_RUTA = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Correcciones manuales de identidad")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_unir = sub.add_parser("unir")
    p_unir.add_argument("local_id")
    p_unir.add_argument("dst_id", type=int)
    p_unir.add_argument("src_id", type=int)
    p_unir.add_argument("--forzar", action="store_true")
    p_unir.add_argument("--ruta", default=DEFAULT_RUTA)

    p_mover = sub.add_parser("mover")
    p_mover.add_argument("local_id")
    p_mover.add_argument("origen_id", type=int)
    p_mover.add_argument("destino_id", type=int)
    p_mover.add_argument("fotos", help="CSV de fotos.id")
    p_mover.add_argument("--ruta", default=DEFAULT_RUTA)

    p_desh = sub.add_parser("deshacer")
    p_desh.add_argument("local_id")
    p_desh.add_argument("backup")
    p_desh.add_argument("--ruta", default=DEFAULT_RUTA)

    p_enc = sub.add_parser("encodings")
    p_enc.add_argument("local_id")
    p_enc.add_argument("codigos", nargs="+")
    p_enc.add_argument("--ruta", default=DEFAULT_RUTA)

    args = ap.parse_args(argv)
    ruta = args.ruta

    try:
        with contextlib.redirect_stdout(sys.stderr):
            if args.cmd == "unir":
                res = mi.unir(ruta, args.local_id, args.dst_id, args.src_id,
                              forzar=args.forzar, actor="humano")
            elif args.cmd == "mover":
                fotos = [x for x in str(args.fotos).split(",") if x.strip()]
                res = mi.mover_fotos(ruta, args.local_id, args.origen_id,
                                     args.destino_id, fotos, actor="humano")
            elif args.cmd == "deshacer":
                res = mi.deshacer(ruta, args.local_id, args.backup)
            else:
                out = mi.contar_encodings(ruta, args.local_id, args.codigos)
                res = {"ok": True, "encodings": out}
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": f"Fallo interno: {exc}"}

    print(json.dumps(res, ensure_ascii=False, default=str))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
