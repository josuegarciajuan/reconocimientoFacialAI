#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Registro de objetos confirmados (spec 41) — motor/objetos.py

Una fotografía enmarcada sobre una mesa se detecta como cara y creaba varias
identidades de la MISMA imagen inmóvil. Este CLI permite marcar, por cámara,
la región donde está el objeto para que no cree identidades nuevas.

Uso::

    # Ver regiones registradas
    motor/venv/bin/python motor/objetos.py list --local 1

    # Añadir una región (coordenadas en PÍXELES del fotograma nativo)
    motor/venv/bin/python motor/objetos.py add --local 1 --cam 24 \
        --bbox 672,324,864,486 --frame 1920x1080 \
        --label foto_enmarcada --nota "marco sobre la mesa, junto a la puerta"

    # Quitar una región (si se mueve la cámara o se retira el objeto)
    motor/venv/bin/python motor/objetos.py revoke --local 1 --id 3f2a1b9c8d7e

Una detección cuyo CENTRO cae dentro de la región NO crea identidad: se guarda
en `motor/object_evidence/` y se cuenta en `objects_suppressed`. Un match seguro
a una identidad existente se publica igual: una persona real delante del marco
no se pierde.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.object_registry import (  # noqa: E402
    add,
    load,
    registry_path,
    revoke,
)


def _parse_bbox(text: str) -> list[float]:
    parts = [p for p in str(text or "").replace(";", ",").split(",") if p.strip()]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError("--bbox requiere x0,y0,x1,y1")
    return [float(p) for p in parts]


def _parse_frame(text: str) -> tuple[float, float]:
    limpio = str(text or "").lower().replace(" ", "")
    if "x" not in limpio:
        raise argparse.ArgumentTypeError("--frame requiere ANCHOxALTO, p. ej. 1920x1080")
    w, h = limpio.split("x", 1)
    return float(w), float(h)


def _norm(bbox: list[float], frame: tuple[float, float]) -> list[float]:
    w, h = frame
    if w <= 0 or h <= 0:
        raise SystemExit("frame inválido")
    x0, y0, x1, y1 = bbox
    out = [max(0.0, min(1.0, x0 / w)), max(0.0, min(1.0, y0 / h)),
           max(0.0, min(1.0, x1 / w)), max(0.0, min(1.0, y1 / h))]
    if not (out[0] < out[2] and out[1] < out[3]):
        raise SystemExit("bbox vacía tras normalizar (¿x1<x0 o y1<y0?)")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Registro de objetos confirmados")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ruta", default=os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")))
    sub = ap.add_subparsers(dest="cmd", required=True)

    add_p = sub.add_parser("add", parents=[common],
                           help="registra una región de objeto")
    add_p.add_argument("--local", type=int, default=1)
    add_p.add_argument("--cam", required=True)
    add_p.add_argument("--bbox", required=True, type=_parse_bbox,
                       help="x0,y0,x1,y1 en píxeles del fotograma")
    add_p.add_argument("--frame", required=True, type=_parse_frame,
                       help="ANCHOxALTO del fotograma nativo")
    add_p.add_argument("--label", default="objeto")
    add_p.add_argument("--nota", default="")
    add_p.add_argument("--por", default="humano")
    add_p.add_argument("--horas", type=float, default=None,
                       help="caducidad en horas (por defecto: sin caducidad)")

    list_p = sub.add_parser("list", parents=[common], help="lista regiones")
    list_p.add_argument("--local", type=int, default=1)

    rev_p = sub.add_parser("revoke", parents=[common],
                           help="desactiva una región")
    rev_p.add_argument("--local", type=int, default=1)
    rev_p.add_argument("--id", required=True)

    args = ap.parse_args(argv)

    if args.cmd == "add":
        import time
        expires = (time.time() + args.horas * 3600.0
                   if args.horas is not None else None)
        entry = add(args.ruta, args.local, camera_id=str(args.cam),
                    bbox_norm=_norm(args.bbox, args.frame),
                    label=args.label, confirmed_by=args.por,
                    expires=expires, note=args.nota)
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        print(f"[objetos] registrado en {registry_path(args.ruta, args.local)}")
        return 0

    if args.cmd == "list":
        entries = load(args.ruta, args.local)
        if not entries:
            print(f"(sin regiones) {registry_path(args.ruta, args.local)}")
            return 0
        for e in entries:
            estado = "activa" if e.get("enabled", True) else "revocada"
            print(f"{e.get('id')}  cam={e.get('camera_id')}  {estado}  "
                  f"{e.get('label')}  bbox_norm={e.get('bbox_norm')}  "
                  f"nota={e.get('note', '')!r}")
        return 0

    if args.cmd == "revoke":
        if revoke(args.ruta, args.local, args.id):
            print(f"[objetos] región {args.id} revocada")
            return 0
        print(f"[objetos] no existe la región {args.id}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
