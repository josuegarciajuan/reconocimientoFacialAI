#!/usr/bin/env python3
"""Calibración de la puntuación barata de frame frente a la calidad real de la cara (F2b).

Pregunta que responde: ¿qué métrica sin inferencia predice mejor la nitidez del crop de
cara? Sin esto, la estrategia E elige frames que no son los mejores (medido en el banco:
calidad relativa 0,68 con E@1.0 frente a la referencia).

Métodos evaluados por frame (todos OpenCV, sin modelo):

- `full`       varianza Laplaciana de todo el frame (reducido)
- `center`     varianza en el 50 % central
- `maxblock`   máximo de la varianza por bloques 4x4 (la cara suele ser la zona nítida)
- `p95block`   percentil 95 de la varianza por bloques (robusto a un solo bloque)
- `tenengrad`  energía de gradiente (Sobel) en el bloque más energético
- `steady`     1 - diferencia con el frame anterior (desenfoque de movimiento)

Para cada clip con caché de detecciones (`bench.build_detection_cache`) calcula la
correlación de Spearman entre cada métrica y `_face_quality` del mejor crop del frame, y el
"oráculo": calidad media del frame elegido tomando el top-K por esa métrica.

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.calibrate_quality \
        --manifest motor/sandbox_stream/banco/cortos/manifest17.json --top-k 1,3
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import cv2
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

from motor.scripts.stream_bench.bench import (  # noqa: E402
    _face_quality, _manifest_clips, cache_path, load_cache, read_frames,
)


def metrics(frame, prev_gray, side=320, box=None) -> dict:
    h, w = frame.shape[:2]
    s = side / float(max(h, w)) if max(h, w) > side else 1.0
    small = cv2.resize(frame, (max(1, int(w * s)), max(1, int(h * s))), interpolation=cv2.INTER_AREA) \
        if s < 1.0 else frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    out = {"full": float(lap.var())}
    hh, ww = gray.shape
    out["center"] = float(lap[hh // 4:3 * hh // 4, ww // 4:3 * ww // 4].var())
    bh, bw = max(1, hh // 4), max(1, ww // 4)
    blocks = []
    for y in range(0, hh - bh + 1, bh):
        for x in range(0, ww - bw + 1, bw):
            blocks.append(float(lap[y:y + bh, x:x + bw].var()))
    if blocks:
        out["maxblock"] = max(blocks)
        out["p95block"] = float(np.percentile(blocks, 95))
    else:
        out["maxblock"] = out["p95block"] = out["full"]
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    ten = gx * gx + gy * gy
    tblocks = [float(ten[y:y + bh, x:x + bw].mean())
               for y in range(0, hh - bh + 1, bh) for x in range(0, ww - bw + 1, bw)]
    out["tenengrad"] = max(tblocks) if tblocks else float(ten.mean())
    if box is not None:
        # predicción realista en producción: la caja del track anterior (expandida)
        bx1, by1, bx2, by2 = (int(v * s) for v in box)
        bx1, by1 = max(0, bx1), max(0, by1)
        bx2, by2 = min(gray.shape[1], bx2), min(gray.shape[0], by2)
        if bx2 - bx1 >= 8 and by2 - by1 >= 8:
            out["trackbox"] = float(lap[by1:by2, bx1:bx2].var())
        else:
            out["trackbox"] = out["maxblock"]
    else:
        out["trackbox"] = out["maxblock"]
    if prev_gray is not None and prev_gray.shape == gray.shape:
        out["steady"] = -float(cv2.absdiff(gray, prev_gray).mean())
    else:
        out["steady"] = 0.0
    return out, gray


def spearman(a, b) -> float:
    if len(a) < 3:
        return 0.0
    ra = np.argsort(np.argsort(np.asarray(a, dtype=float)))
    rb = np.argsort(np.argsort(np.asarray(b, dtype=float)))
    ra = ra - ra.mean()
    rb = rb - rb.mean()
    den = float(np.sqrt((ra ** 2).sum() * (rb ** 2).sum()))
    return float((ra * rb).sum() / den) if den else 0.0


def analyze_clip(clip: str, top_k=(1, 3), sharp_ref: float = 200.0) -> dict:
    cache = load_cache(cache_path(clip, 1280, sharp_ref))
    if cache is None:
        raise SystemExit(f"falta caché de detecciones para {clip}")
    cache = {int(k): v for k, v in cache.items()}
    rows = []
    prev = None
    last_box = None
    prev_idx = None
    for i, _ts, frame in read_frames(clip):
        dets = cache.get(i) or []
        if not dets:
            # sin detección: se conserva la última caja (como haría el tracker) pero
            # el frame no entra en la correlación (no hay cara que puntuar)
            prev = None
            continue
        q = max(_face_quality(frame, d[0], sharp_ref) for d in dets)
        box = None
        if last_box is not None and prev_idx is not None and (i - prev_idx) <= 25:
            # caja del último frame con detección, expandida un 20 %
            x1, y1, x2, y2 = last_box
            w, h = x2 - x1, y2 - y1
            box = (x1 - 0.1 * w, y1 - 0.1 * h, x2 + 0.1 * w, y2 + 0.1 * h)
        m, gray = metrics(frame, prev, box=box)
        prev = gray
        prev_idx = i
        last_box = max(dets, key=lambda d: _face_quality(frame, d[0], sharp_ref))[0]
        rows.append((i, q, m))
    if len(rows) < 5:
        return {"clip": os.path.basename(clip), "frames": len(rows), "metrics": {}}
    qs = [r[1] for r in rows]
    res = {"clip": os.path.basename(clip), "frames": len(rows), "metrics": {},
           "oracle_best": round(float(np.mean(qs)), 2)}
    keys = list(rows[0][2].keys())
    for k in keys:
        vals = [r[2][k] for r in rows]
        entry = {"spearman": round(spearman(vals, qs), 3)}
        for K in top_k:
            # Ventana de K frames: ratio = calidad(elegida por la métrica) / mejor de la
            # ventana. 1.0 = la métrica elige el mejor frame posible de cada ventana.
            ratios = []
            for start in range(0, len(rows), K):
                win = rows[start:start + K]
                if len(win) < 2:
                    continue
                chosen = max(win, key=lambda r: r[2][k])[1]
                best = max(r[1] for r in win)
                if best > 0:
                    ratios.append(min(1.0, chosen / best))
            entry[f"ratio_top{K}"] = round(float(np.mean(ratios)), 3) if ratios else None
        res["metrics"][k] = entry
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--top-k", default="1,3")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    top_k = tuple(int(x) for x in args.top_k.split(","))
    clips = _manifest_clips(args.manifest)
    out = {"clips": [analyze_clip(c, top_k) for c in clips]}

    agg: dict[str, list] = {}
    for c in out["clips"]:
        for k, v in c["metrics"].items():
            agg.setdefault(k, []).append(v)
    out["summary"] = {k: {m: round(float(np.mean([e[m] for e in v])), 3) for m in v[0]}
                      for k, v in agg.items()}
    print(f"{'métrica':12s}" + "".join(f"{'K=' + str(K):>10}" for K in top_k) + f"{'spearman':>10}")
    for k, v in out["summary"].items():
        print(f"{k:12s}" + "".join(f"{v['ratio_top' + str(K)]:>10}" for K in top_k)
              + f"{v['spearman']:>10}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
