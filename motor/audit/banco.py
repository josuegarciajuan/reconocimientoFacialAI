"""Banco de evaluación etiquetado (SOLO LECTURA de datos).

`motor/audit/banco/etiquetas.json` mapea `persona_id` (BD) -> INDIVIDUO (una
etiqueta humana: "paco", "juanra"...). Es la base para medir acierto,
duplicados e infiltración de cada ronda sin depender de cruzar el panel a mano.

Formato:
    {"1": "paco", "2": "paco", "3": "xelo", ...}

`python -m motor.audit.banco --ruta . --exportar` imprime una plantilla con las
personas actuales para rellenar/ajustar.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys


def ruta_etiquetas(ruta: str) -> str:
    return os.path.join(ruta, "motor", "audit", "banco", "etiquetas.json")


def load(ruta: str) -> dict[int, str]:
    p = ruta_etiquetas(ruta)
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    out = {}
    for k, v in raw.items():
        try:
            out[int(k)] = str(v)
        except (TypeError, ValueError):
            continue
    return out


def save(ruta: str, etiquetas: dict[int, str]) -> str:
    p = ruta_etiquetas(ruta)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({str(k): v for k, v in sorted(etiquetas.items())},
                  fh, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p


def exportar_plantilla(ruta: str) -> dict[int, str]:
    """Personas actuales con la etiqueta que ya tuvieran (o vacía)."""
    existentes = load(ruta)
    try:
        out = subprocess.check_output(
            ["mysql", "reconocimientofacial", "-N", "-e",
             "select id, cod_interno from personas order by id"]).decode()
    except (OSError, subprocess.CalledProcessError):
        return existentes
    nuevas = dict(existentes)
    for line in out.strip().split("\n"):
        if not line:
            continue
        pid = int(line.split("\t")[0])
        nuevas.setdefault(pid, "")
    return nuevas


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--exportar", action="store_true",
                    help="escribe/actualiza la plantilla con las personas actuales")
    args = ap.parse_args(argv)
    if args.exportar:
        p = save(args.ruta, exportar_plantilla(args.ruta))
        print(f"plantilla escrita en {p}: rellena los INDIVIDUOS (\"\" = sin etiquetar)")
        return 0
    et = load(args.ruta)
    print(f"{len(et)} personas etiquetadas en {ruta_etiquetas(args.ruta)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
