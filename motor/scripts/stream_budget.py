#!/usr/bin/env python3
"""Presupuesto de cómputo del motor (Fase 0 del análisis de stream) — embudo + hardware.

Lee `motor/logs/embudo_<local>.jsonl` (solo lectura) y calcula, por cámara y franja:

- frames analizados, caras detectadas, guardadas, borrosas y deduplicadas;
- **ratio de redundancia** = `(detectadas - guardadas) / detectadas` (cuánto del coste
  de inferencia no acaba en evidencia útil);
- vídeos/hora y segundos de vídeo procesados vs segundos de reloj (backlog real);
- percentiles de latencia (`extract`) y de espera en cola.

Además mide el coste de una inferencia aislada (`det@1280` + `@640`) si se pide
`--bench`, para cruzar demanda con capacidad con datos propios de la máquina.

Uso:

    motor/venv/bin/python motor/scripts/stream_budget.py --local 1 --since-hours 168
    motor/venv/bin/python motor/scripts/stream_budget.py --local 1 --bench --json
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from motor.core.embudo import leer_eventos, resumir, resumir_latencia  # noqa: E402

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))


def _ts(evento: dict) -> float:
    for k in ("t", "ts", "t_ini", "t_clip"):
        v = evento.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return 0.0


def resumen_por_camara(eventos: list, desde_horas: float | None = None) -> dict:
    corte = time.time() - desde_horas * 3600 if desde_horas else 0.0
    por_cam: dict[str, dict] = {}
    for ev in eventos:
        if ev.get("tipo") != "video":
            continue
        if corte and _ts(ev) < corte:
            continue
        cam = str(ev.get("cam", "?"))
        d = por_cam.setdefault(cam, {k: 0 for k in (
            "videos", "frames", "detect", "guard", "borroso", "dedup", "cuerpos", "cruces")})
        d["videos"] += 1
        d["frames"] += int(ev.get("frames") or 0)
        d["detect"] += int(ev.get("caras_detect") or 0)
        d["guard"] += int(ev.get("caras_guard") or 0)
        d["borroso"] += int(ev.get("caras_borroso") or 0)
        d["dedup"] += int(ev.get("caras_dedup") or 0)
        d["cuerpos"] += int(ev.get("cuerpos") or 0)
        d["cruces"] += int(ev.get("cruces") or 0)
    for d in por_cam.values():
        det = d["detect"] or 1
        d["redundancia"] = round((d["detect"] - d["guard"]) / det, 3)
        d["caras_por_video"] = round(d["detect"] / max(1, d["videos"]), 2)
        d["frames_por_video"] = round(d["frames"] / max(1, d["videos"]), 1)
    return por_cam


def bench_inferencia(det_sizes=(1280, 640), reps: int = 5) -> dict:
    """Coste ms/frame de RetinaFace a cada `det_size` con la config real.

    Usa una imagen sintética (no necesita datos de producción) y la misma ruta que el
    motor (`motor.core.model.analyze`). Aviso: mide la máquina donde se ejecuta.
    """
    import numpy as np
    from motor.core.model import analyze

    rng = np.random.default_rng(0)
    img = rng.integers(0, 255, (1080, 1920, 3), dtype=np.uint8)
    out = {}
    for size in det_sizes:
        analyze(img, det_size=(64, 64), min_score=0.99)  # calienta carga de modelos
        t0 = time.time()
        for _ in range(reps):
            analyze(img, det_size=(size, size), min_score=0.3)
        out[str(size)] = round((time.time() - t0) / reps * 1000.0, 1)
    return out


def informe(local_id, ruta=PROYECTO, since_hours=None, bench=False) -> dict:
    eventos = leer_eventos(ruta, local_id)
    res = resumir(eventos, desde=None)
    lat = resumir_latencia(eventos, desde=None)
    por_cam = resumen_por_camara(eventos, since_hours)
    total_caras = sum(d["detect"] for d in por_cam.values())
    total_guard = sum(d["guard"] for d in por_cam.values())
    out = {
        "local_id": local_id,
        "since_hours": since_hours,
        "eventos": len(eventos),
        "resumen": res,
        "latencia": lat,
        "por_camara": por_cam,
        "totales": {
            "caras_detectadas": total_caras,
            "caras_guardadas": total_guard,
            "redundancia_global": round((total_caras - total_guard) / (total_caras or 1), 3),
        },
    }
    if bench:
        out["bench_ms_por_frame"] = bench_inferencia()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", type=int, default=1)
    ap.add_argument("--ruta", default=PROYECTO)
    ap.add_argument("--since-hours", type=float, default=None)
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    data = informe(args.local, args.ruta, args.since_hours, args.bench)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    t = data["totales"]
    print(f"local {args.local} | eventos {data['eventos']} | "
          f"caras {t['caras_detectadas']} (redundancia {t['redundancia_global']:.0%})")
    cam_fmt = "{:>4} {:>7} {:>9} {:>7} {:>7} {:>8} {:>7}"
    print(cam_fmt.format("cam", "videos", "frames", "caras", "guard", "dedup%", "redund"))
    for cam, d in sorted(data["por_camara"].items(), key=lambda kv: -kv[1]["frames"]):
        dedup = d["dedup"] / max(1, d["detect"])
        print(cam_fmt.format(cam, d["videos"], d["frames"], d["detect"], d["guard"],
                             f"{dedup:.0%}", f"{d['redundancia']:.0%}"))
    if "bench_ms_por_frame" in data:
        for size, ms in data["bench_ms_por_frame"].items():
            print(f"inferencia det@{size}: {ms} ms/frame -> {1000/ms:.2f} fps por worker")
    return 0


if __name__ == "__main__":
    sys.exit(main())
