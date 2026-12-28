"""Diagnóstico de geometría substream → principal por cámara (solo lectura).

Uso: python -m motor.audit.geometria_hq [--ruta R] [--json]

Lee stream_status*.json y, para cada cámara, muestra resolución del substream y
del principal, si el aspect coincide y qué calibración aplica `calibrar_geometria`
(escala, escala anisótropa o ninguna). No abre conexiones ni modifica nada.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default="/root/reconocimientoFacial")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = []
    for name in ("stream_status.json", "stream_status_viavalentia.json"):
        st = _load(os.path.join(args.ruta, "motor", "logs", name))
        if not st:
            continue
        geo_keys = ((st.get("hq_history") or {}).get("geometry") or {}).get(
            "keys") or {}
        for c in st.get("cameras") or []:
            eff = c.get("stream_effective") or {}
            sw, sh = eff.get("width"), eff.get("height")
            mw, mh = eff.get("main_width"), eff.get("main_height")
            if not (sw and sh and mw and mh):
                continue
            asp_s, asp_m = float(sw) / float(sh), float(mw) / float(mh)
            diff = abs(asp_s - asp_m) / asp_m
            item = {
                "local": name, "camera_id": c.get("camera_id"),
                "sub": [sw, sh], "main": [mw, mh],
                "aspect_sub": round(asp_s, 3),
                "aspect_main": round(asp_m, 3),
                "aspect_diff_pct": round(100.0 * diff, 1),
                "sx": round(float(mw) / float(sw), 3),
                "sy": round(float(mh) / float(sh), 3),
                "anisotropo": abs((float(mw) / float(sw))
                                  - (float(mh) / float(sh))) > 0.01,
                "calibrada": bool(geo_keys.get(str(c.get("camera_id")))),
            }
            item["veredicto"] = (
                "escala" if diff <= 0.01 else
                "escala_anisotropa (mismo canal, por validar)" if
                eff.get("label") and str(eff.get("label")) != str(
                    eff.get("main_label")) else "sin_geometria")
            out.append(item)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for it in out:
            print(f"{it['camera_id']:>3} sub {it['sub'][0]}x{it['sub'][1]} "
                  f"main {it['main'][0]}x{it['main'][1]} "
                  f"aspect {it['aspect_sub']}/{it['aspect_main']} "
                  f"dif={it['aspect_diff_pct']}% sx={it['sx']} sy={it['sy']} "
                  f"calibrada={it['calibrada']} -> {it['veredicto']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
