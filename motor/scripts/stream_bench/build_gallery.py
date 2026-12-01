#!/usr/bin/env python3
"""Construye la galería de una persona desde clips guiados — stream_bench/build_gallery.py

Toma uno o varios clips (los de la escena de enrolamiento), detecta caras en todos los
frames, se queda con las de mejor calidad (nítida, frontal, tamaño suficiente) y calcula un
embedding medio L2-normalizado. Salida en el formato que consume `live_shadow.py` y el
laboratorio de identidad:

    [{"person_id": 1, "label": "josue", "embedding": [...512...], "n_frames": 37}]

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.build_gallery \
        --clip motor/sandbox_stream/guiado/E1_enrol_cam14.mp4 \
        --clip motor/sandbox_stream/guiado/E1_enrol_cam14_gafas.mp4 \
        --label josue --person-id 1 \
        --out motor/sandbox_stream/galeria_josue.json

Criterios de selección (los mismos que usa el motor para "buena cara"):
- `det_score` >= `--min-det` (0,5 por defecto),
- nitidez (`face_sharpness`) >= `--min-sharp` (60),
- pose frontal: |yaw| <= 30, |pitch| <= 25,
- ancho de cara >= `--min-width` px (80 por defecto).
Se guardan las `--keep` mejores (20 por defecto) y se promedia su embedding.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))


def recolectar(clips: list[str], min_det=0.5, min_sharp=60.0, min_width=80,
               yaw_max=30.0, pitch_max=25.0, max_frames: int | None = None) -> list[dict]:
    """Devuelve caras candidatas con su embedding y su puntuación de calidad."""
    import cv2

    from motor.core.model import analyze
    from motor.core.quality import face_sharpness

    cand: list[dict] = []
    for clip in clips:
        cap = cv2.VideoCapture(clip)
        if not cap.isOpened():
            print(f"AVISO: no se puede abrir {clip}", file=sys.stderr)
            continue
        i = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            i += 1
            if max_frames and i > max_frames:
                break
            for f in analyze(frame, det_size=(1280, 1280), min_score=min_det):
                x1, y1, x2, y2 = f.bbox
                w = x2 - x1
                if w < min_width:
                    continue
                if abs(float(f.yaw)) > yaw_max or abs(float(f.pitch)) > pitch_max:
                    continue
                sharp = face_sharpness(frame, f)
                if sharp < min_sharp:
                    continue
                cand.append({
                    "clip": os.path.basename(clip), "frame": i,
                    "sharp": round(float(sharp), 1), "width": int(w),
                    "yaw": round(float(f.yaw), 1), "det": round(float(f.det_score), 3),
                    "embedding": np.asarray(f.embedding, dtype=np.float32),
                })
        cap.release()
    return cand


def construir(cand: list[dict], keep: int = 20) -> tuple[np.ndarray | None, dict]:
    if not cand:
        return None, {"n_frames": 0}
    cand.sort(key=lambda c: (c["sharp"], c["width"]), reverse=True)
    top = cand[:keep]
    mat = np.vstack([c["embedding"] for c in top])
    mean = mat.mean(axis=0)
    n = float(np.linalg.norm(mean))
    if n <= 0:
        return None, {"n_frames": len(top)}
    mean = mean / n
    sims = mat @ mean
    return mean, {
        "n_frames": len(top),
        "sharp_medio": round(float(np.mean([c["sharp"] for c in top])), 1),
        "ancho_medio": round(float(np.mean([c["width"] for c in top])), 1),
        "consistencia": round(float(sims.mean()), 3),
        "clips": sorted({c["clip"] for c in top}),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip", action="append", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--person-id", type=int, default=1)
    ap.add_argument("--out", required=True)
    ap.add_argument("--keep", type=int, default=20)
    ap.add_argument("--min-det", type=float, default=0.5)
    ap.add_argument("--min-sharp", type=float, default=60.0)
    ap.add_argument("--min-width", type=int, default=80)
    args = ap.parse_args()

    cand = recolectar(args.clip, min_det=args.min_det, min_sharp=args.min_sharp,
                      min_width=args.min_width)
    emb, info = construir(cand, keep=args.keep)
    if emb is None:
        print(f"ERROR: sin caras válidas ({len(cand)} candidatas descartadas)", file=sys.stderr)
        return 3
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump([{"person_id": args.person_id, "label": args.label,
                    "embedding": [float(v) for v in emb], **info}], fh)
    print(json.dumps({"label": args.label, "out": args.out, **info}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
