#!/usr/bin/env python3
"""Exporta el banco etiquetable de presencias sin identificar (spec 50, Fase 0).

Genera un CSV plantilla con un caso por avistamiento `sin_rostro` de calidad
(motivos `small_face`, `low_sharpness`, `low_det_score`, `low_faceness`,
`candidate_pending`, `accumulating`) para que una persona marque si la cara es
reconocible y de quién es. Ese CSV alimenta:

- `motor/audit/entrenar_calidad.py` (columna `etiqueta`: 1 fiable / 0 no), y
- la evaluación de si el SR mejora la discriminación (Fase 4).

Columnas: `avistamiento_id,local,camara,ts,foto_id,lado,nitidez,faceness,pose,
motivo,source,etiqueta,persona`. `etiqueta` y `persona` van vacías.

Uso:
    python -m motor.audit.banco_sin_rostro [--ruta .] [--local 1] [--limite 300] \
        --out banco.csv
"""
from __future__ import annotations

import argparse
import collections
import csv
import glob
import json
import os
import sys

MOTIVOS_CALIDAD = {
    "small_face", "low_sharpness", "low_det_score", "low_faceness",
    "candidate_pending", "accumulating", "gray_pending", "small_face_existing",
}


def _base_motivo(reason: str) -> str:
    return str(reason or "").split(":")[0]


def leer_por_motivo(ruta: str, local: str | None = None,
                    limite: int = 0) -> list[dict]:
    """Lee los sidecars `sin_rostro` de motivos de calidad, ordenados por ts."""
    base = os.path.join(ruta, "motor", "avist_sidecar")
    if not os.path.isdir(base):
        return []
    locales = [local] if local else sorted(
        d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)))
    filas = []
    for loc in locales:
        for p in glob.glob(os.path.join(base, str(loc), "*.json")):
            try:
                with open(p, encoding="utf-8") as fh:
                    s = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(s, dict) or s.get("estado") != "sin_rostro":
                continue
            motivo = _base_motivo(str(s.get("reason") or ""))
            if motivo not in MOTIVOS_CALIDAD:
                continue
            filas.append({
                "avistamiento_id": os.path.splitext(os.path.basename(p))[0],
                "local": str(loc),
                "camara": str(s.get("camera_id") or ""),
                "ts": str(s.get("ts_ini") or ""),
                "foto_id": str(s.get("foto_id") or ""),
                "lado": _fmt(s.get("mejor_lado_px")),
                "nitidez": _fmt(s.get("mejor_nitidez")),
                "faceness": _fmt(s.get("mejor_faceness")),
                "pose": str(s.get("pose_mejor") or ""),
                "motivo": motivo,
                "source": str(s.get("source") or ""),
                "etiqueta": "",
                "persona": "",
            })
    filas.sort(key=lambda f: f["ts"], reverse=True)
    if limite and limite > 0:
        filas = filas[:int(limite)]
    return filas


def _fmt(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return ""


COLS = ["avistamiento_id", "local", "camara", "ts", "foto_id", "lado",
        "nitidez", "faceness", "pose", "motivo", "source", "etiqueta",
        "persona"]


def escribir_csv(filas: list[dict], path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        for f in filas:
            w.writerow({k: f.get(k, "") for k in COLS})


def resumen(filas: list[dict]) -> dict:
    return dict(collections.Counter(f["motivo"] for f in filas))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default=None)
    ap.add_argument("--limite", type=int, default=300)
    ap.add_argument("--out", default="banco_sin_rostro.csv")
    args = ap.parse_args(argv)
    filas = leer_por_motivo(args.ruta, args.local, args.limite)
    if not filas:
        print("error: sin candidatos de calidad en avist_sidecar", file=sys.stderr)
        return 2
    escribir_csv(filas, args.out)
    print(f"{len(filas)} casos -> {args.out}  {resumen(filas)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
