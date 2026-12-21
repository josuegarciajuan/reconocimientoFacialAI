"""Comparacion emparejada de calidad antes/despues (V4.4 U06.03).

Compara el MISMO caso antes y despues de un tratamiento. Separa el resultado
visual (dimensiones/nitidez/ruido) del resultado de clasificacion. NO usa
reconstrucciones generativas como prueba de identidad; nunca infiere identidad.
"""
from __future__ import annotations

import json
import sys


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _delta(a, b):
    fa, fb = _f(a), _f(b)
    if fa is None or fb is None:
        return None
    return round(fb - fa, 4)


def comparar_par(par: dict) -> dict:
    antes = par.get("antes") or {}
    despues = par.get("despues") or {}
    visual = {
        "native_width_igual": (antes.get("native_width")
                               == despues.get("native_width")),
        "final_width_delta": _delta(antes.get("final_width"),
                                    despues.get("final_width")),
        "final_height_delta": _delta(antes.get("final_height"),
                                     despues.get("final_height")),
        "sharpness_delta": _delta(antes.get("sharpness"),
                                  despues.get("sharpness")),
        "noise_delta": _delta(antes.get("noise"), despues.get("noise")),
        "original_conservado": bool(antes.get("provenance") is not None
                                    and despues.get("provenance") is not None),
    }
    cla = {
        "clasificacion_antes": par.get("clasificacion_antes"),
        "clasificacion_despues": par.get("clasificacion_despues"),
        "misma_clasificacion": (par.get("clasificacion_antes")
                                == par.get("clasificacion_despues")),
        "reconstruccion_generativa_usada": bool(
            par.get("reconstruccion_generativa")),
    }
    return {"caso": par.get("caso"), "visual": visual,
            "clasificacion": cla}


def comparar_pares(pares: list[dict]) -> dict:
    res = [comparar_par(p) for p in (pares or []) if isinstance(p, dict)]
    return {
        "n": len(res),
        "resultados": res,
        "mejora_nitidez": sum(1 for r in res
                              if (r["visual"]["sharpness_delta"] or 0) > 0),
        "original_conservado": all(r["visual"]["original_conservado"]
                                   for r in res) if res else None,
    }


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Comparacion emparejada de calidad")
    ap.add_argument("--pares", required=True, help="JSON con lista de pares")
    args = ap.parse_args(argv)
    with open(args.pares, encoding="utf-8") as fh:
        data = json.load(fh)
    ps = data.get("pares") if isinstance(data, dict) else data
    print(json.dumps(comparar_pares(ps or []), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
