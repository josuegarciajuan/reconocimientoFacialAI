#!/usr/bin/env python3
"""Une los resultados de `analyze_passes.py` y emite el informe — report_passes.py

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.report_passes \
        --in motor/sandbox_stream/resultados/pasos_g*.json \
        --demanda-clips-hora 863 --capacidad-inf-s 2.5 \
        --out docs/specs/26-resultados-pasos.md

`--demanda-clips-hora` y `--capacidad-inf-s` vienen de la sonda (`live_probe.py`) y del
benchmark de inferencia (`stream_budget.py --bench`): con ellos se calcula si la política
cabe en hora punta.
"""
from __future__ import annotations

import argparse
import glob
import json
import statistics
import sys


def _inf_s(clips_hora: float, clip_s: float, fps: float, inf_por_frame: float) -> float:
    """Inferencias/s que exige la demanda: clips/h × s de vídeo por clip × fps × fracción."""
    return (clips_hora / 3600.0) * clip_s * fps * inf_por_frame


def cargar(patrones: list[str]) -> list[dict]:
    filas = []
    for pat in patrones:
        for p in sorted(glob.glob(pat)):
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            filas.extend(data.get("detalle", []))
    return filas


def agregar(filas: list[dict]) -> list[dict]:
    por: dict[str, list] = {}
    for f in filas:
        por.setdefault(f["politica"], []).append(f)
    out = []
    for pol, rows in por.items():
        pasos = sum(r["pasos"] for r in rows)
        out.append({
            "politica": pol,
            "clips": len({r["clip"] for r in rows}),
            "pasos": pasos,
            "fidelidad_mediana": round(statistics.median([r["fidelidad_mediana"]
                                                          for r in rows]), 3),
            "fidelidad_p10": round(statistics.median([r["fidelidad_p10"] for r in rows]), 3),
            "acierto_identidad": round(statistics.mean([r["acierto_identidad"]
                                                        for r in rows]), 3),
            "perdidos_pct": round(statistics.mean([r["perdidos_pct"] for r in rows]), 1),
            "inf_por_frame": round(statistics.mean([r["inf_por_frame"] for r in rows]), 4),
        })
    out.sort(key=lambda r: r["inf_por_frame"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="entrada", nargs="+", required=True)
    ap.add_argument("--demanda-clips-hora", type=float, default=0.0)
    ap.add_argument("--capacidad-inf-s", type=float, default=0.0)
    ap.add_argument("--fps-motor", type=float, default=12.0)
    ap.add_argument("--clip-s-medio", type=float, default=11.0,
                    help="duración media de clip medida por la sonda")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    resumen = agregar(cargar(args.entrada))
    if not resumen:
        print("sin resultados", file=sys.stderr)
        return 2

    lineas = ["| Política | Clips | Pasos | Fidelidad | p10 | Identidad | Perdidos | "
              "Ahorro | Inf/s necesarias | Cabe en hora punta |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|:--:|"]
    for r in resumen:
        ahorro = 1.0 / max(1e-9, r["inf_por_frame"])
        inf_s = _inf_s(args.demanda_clips_hora, args.clip_s_medio, args.fps_motor,
                       r["inf_por_frame"])
        cabe = "sí" if args.capacidad_inf_s and inf_s <= args.capacidad_inf_s else "no"
        lineas.append(
            f"| `{r['politica']}` | {r['clips']} | {r['pasos']} | "
            f"{r['fidelidad_mediana']:.3f} | {r['fidelidad_p10']:.3f} | "
            f"{r['acierto_identidad']:.3f} | {r['perdidos_pct']:.1f} % | "
            f"{ahorro:.1f}× | {inf_s:.2f} | {cabe} |")
    texto = "\n".join(lineas) + "\n"

    if args.demanda_clips_hora and args.capacidad_inf_s:
        texto += (f"\nDemanda medida: **{args.demanda_clips_hora:.0f} clips/hora**. "
                  f"Capacidad de `mail`: **{args.capacidad_inf_s:.1f} inferencias/s** "
                  f"(~{args.capacidad_inf_s * 3600:.0f}/hora a 1280).\n")
        inf_s_actual = _inf_s(args.demanda_clips_hora, args.clip_s_medio, args.fps_motor,
                              0.5)
        texto += (f"Con el ajuste actual (`face_every=2`) la demanda sería "
                  f"{inf_s_actual:.1f} inf/s, "
                  f"{inf_s_actual / max(1e-9, args.capacidad_inf_s):.1f}× la capacidad.\n")

    print(texto)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(texto)
        print(f"informe -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
