"""Capacidades de material historico por fuente (V4.4 U01.04, solo lectura).

Clasifica cada fuente en una de cuatro categorias SIN tocar hardware ni
configuracion fisica de camaras y SIN afirmar que se puede recuperar una imagen
pasada que nunca se almaceno:

  - historico_disponible_verificable
  - historico_disponible_incertidumbre
  - historico_no_disponible
  - capacidad_no_verificada
"""
from __future__ import annotations

import json
import sys


def clasificar_capacidad(info: dict | None) -> str:
    """Clasifica una fuente a partir de sus hechos verificados (True/False/None)."""
    if not isinstance(info, dict):
        return "capacidad_no_verificada"
    hist = info.get("historico_almacenado")
    if hist is False:
        return "historico_no_disponible"
    if hist is None:
        return "capacidad_no_verificada"
    # historico_almacenado == True
    verif = info.get("timestamp_origen_verificable")
    interfaz = info.get("interfaz_solo_lectura")
    if verif is True and interfaz is True:
        return "historico_disponible_verificable"
    if verif is True or interfaz is True:
        return "historico_disponible_incertidumbre"
    if verif is None or interfaz is None:
        return "capacidad_no_verificada"
    return "historico_disponible_incertidumbre"


def clasificar_fuentes(fuentes: list[dict]) -> list[dict]:
    out = []
    for f in fuentes or []:
        if not isinstance(f, dict):
            continue
        out.append({
            "fuente": f.get("fuente") or f.get("name") or "",
            "clasificacion": clasificar_capacidad(f),
            "hechos": {
                "historico_almacenado": f.get("historico_almacenado"),
                "timestamp_origen_verificable": f.get("timestamp_origen_verificable"),
                "interfaz_solo_lectura": f.get("interfaz_solo_lectura"),
            },
        })
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Capacidades historicas por fuente")
    ap.add_argument("--fuentes", required=True, help="JSON con lista de fuentes")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    with open(args.fuentes, encoding="utf-8") as fh:
        data = json.load(fh)
    fs = data.get("fuentes") if isinstance(data, dict) else data
    res = clasificar_fuentes(fs or [])
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
