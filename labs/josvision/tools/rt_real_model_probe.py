#!/usr/bin/env python3
"""Sonda reproducible del proveedor REAL de pose en servidor (RT-04).

Ejecutar con un Python que tenga el extra ``pose-mediapipe`` (venv propio de
JosVision). Usa el modelo ya autorizado del repositorio
(``pose_landmarker_lite.task``, Apache-2.0, sha256 fijado) y un modelo de sonda
sintetico; opcionalmente una imagen de prueba local.

Salida: JSON por stdout con identidad del proveedor, hash del modelo, tiempos
(carga, primera inferencia, p50/p95 de 30 inferencias), estados devueltos y
contadores. Nunca guarda ni imprime imagenes ni datos personales.

Uso:
    PYTHONPATH=packages/josvision-runtime/src \
      /root/.venvs/josvision-runtime/bin/python labs/josvision/tools/rt_real_model_probe.py \
      [--image <ruta local>] [--frames 30]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
MODEL = os.path.join(LAB, "src", "josvision_lab", "labui-assets", "pose_landmarker_lite.task")


def _encode_jpeg(bgr) -> bytes:
    import cv2
    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    if not ok:
        raise RuntimeError("no se pudo codificar JPEG")
    return bytes(buf)


def _pattern_jpeg(idx: int) -> tuple[bytes, int, int]:
    import numpy as np
    h, w = 240, 320
    img = np.full((h, w, 3), (36, 26, 20), dtype=np.uint8)
    for i in range(8):
        on = (idx >> i) & 1
        x0 = 10 + i * 18
        img[10:10 + (24 if on else 8), x0:x0 + 12] = (248, 189, 56) if on else (80, 60, 50)
    x = 40 + (idx * 7) % 200
    img[120:160, x:x + 20] = (11, 158, 245)
    return _encode_jpeg(img), w, h


def _file_jpeg(path: str) -> tuple[bytes, int, int]:
    import cv2
    img = cv2.imread(path, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("imagen ilegible")
    h, w = img.shape[0], img.shape[1]
    return _encode_jpeg(img), w, h


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="")
    ap.add_argument("--frames", type=int, default=30)
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args(argv)

    from josvision_runtime.inference import MediaPipePoseProvider

    provider = MediaPipePoseProvider(model_path=args.model)
    info = provider.info().as_dict()
    if not info["available"]:
        print(json.dumps({"ok": False, "provider": info}, ensure_ascii=False))
        return 3
    warm = provider.warmup()
    timings = []
    statuses: dict = {}
    frames_out = []
    shots = []
    if args.image and os.path.isfile(args.image):
        payload, w, h = _file_jpeg(args.image)
        shots.append(("image", payload, w, h))
    else:
        for i in range(args.frames):
            payload, w, h = _pattern_jpeg(i)
            shots.append((f"synthetic-{i}", payload, w, h))
    for name, payload, w, h in shots:
        t0 = time.perf_counter()
        try:
            out = provider.infer(payload, w, h, "jpeg")
        except Exception as exc:  # noqa: BLE001
            statuses[f"error:{type(exc).__name__}"] = statuses.get(f"error:{type(exc).__name__}", 0) + 1
            continue
        ms = (time.perf_counter() - t0) * 1000.0
        timings.append(round(ms, 3))
        key = f"{out.status}:{out.reason or 'ok'}"
        statuses[key] = statuses.get(key, 0) + 1
        if len(frames_out) < 3:
            visible = sum(1 for j in out.joints.values() if j.get("visible"))
            frames_out.append({"frame": name, "status": out.status, "reason": out.reason,
                               "quality": out.quality, "detected": out.detected,
                               "joints_total": len(out.joints), "joints_visible": visible,
                               "has_left_wrist": "left_wrist" in out.joints,
                               "has_right_wrist": "right_wrist" in out.joints})
    provider.close()
    timings_sorted = sorted(timings)
    def pct(p):
        if not timings_sorted:
            return None
        i = min(len(timings_sorted) - 1, max(0, int(round((p / 100.0) * (len(timings_sorted) - 1)))))
        return timings_sorted[i]
    result = {
        "ok": bool(timings),
        "provider": info,
        "warmup": warm,
        "frames_inferred": len(timings),
        "inference_ms": {
            "p50": round(statistics.median(timings), 3) if timings else None,
            "p95": pct(95), "max": round(max(timings), 3) if timings else None,
            "mean": round(statistics.fmean(timings), 3) if timings else None,
        },
        "statuses": statuses,
        "sample_results": frames_out,
        "input": "image" if (args.image and os.path.isfile(args.image)) else "synthetic",
        "python": sys.version.split()[0],
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    # linea intencionadamente invalida si el import anterior tiene sintaxis rara
    sys.exit(main())
