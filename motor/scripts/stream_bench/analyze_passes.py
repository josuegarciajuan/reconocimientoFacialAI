#!/usr/bin/env python3
"""Prueba de identidad sobre pasos reales, sin enrolar a nadie — analyze_passes.py

Idea: en vez de comparar contra una galería (no hay personas enroladas en dev), se usa el
propio banco como verdad. Se procesa cada clip UNA vez con el detector de producción, se
guardan cajas, calidad y embeddings por frame, y con eso:

1. **Referencia**: se agrupan las caras por paso (presencia) y se calcula el centroide de
   embeddings de cada paso con sus mejores caras. Los pasos se agrupan en identidades con
   el criterio del motor (`RF_CLUSTER_COSINE`, 0,50).
2. **Políticas**: cada política decide en qué frames se infiere. Con las detecciones ya
   calculadas se simula su elección (misma semántica que en directo, coste 0) y se compara
   con la referencia:
   - `fidelidad` = coseno entre la cara elegida y el centroide del paso (1,0 = la mejor);
   - `acierto_identidad` = la cara elegida cae en el mismo grupo de identidad que el paso;
   - `perdidos` = pasos donde la política no elige ninguna cara;
   - `inferencias` por frame y `inf_s` a 12 fps.

El coste de inferencia real de cada política es el que tendría en directo: nº de frames en
los que pide detección × coste por inferencia.

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.analyze_passes \
        --clips motor/sandbox_stream/pasos/16/*.mp4 --fps-target 12 \
        --policies 2,3,5,8,12,24,D,E@1.0 --out motor/sandbox_stream/resultados/pasos.json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import time

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

from motor.scripts.stream_bench.bench import (  # noqa: E402
    _face_quality, decim_for, read_frames,
)


# --------------------------------------------------------------------------- una pasada
def procesar_clip(clip: str, decim: int, det_size: int = 1280,
                  min_score: float = 0.35, sharp_ref: float = 200.0) -> dict:
    """Detecta en los frames decimados y guarda cajas, calidad y embeddings."""
    from motor.core.model import analyze

    frames: dict[int, list] = {}
    orden: list[int] = []
    t0 = time.time()
    for i, _ts, frame in read_frames(clip, decim=decim):
        faces = analyze(np.asarray(frame), det_size=(det_size, det_size),
                        min_score=min_score)
        if not faces:
            continue
        orden.append(i)
        frames[i] = [{
            "bbox": [float(v) for v in f.bbox],
            "q": float(_face_quality(frame, f.bbox, sharp_ref)),
            "emb": np.asarray(f.embedding, dtype=np.float32),
            "w": float(f.bbox[2] - f.bbox[0]),
        } for f in faces]
    return {"clip": os.path.basename(clip), "frames": frames, "orden": orden,
            "decim": decim, "segundos": round(time.time() - t0, 1)}


def pasos_y_grupos(data: dict, gap_frames: int = 18, cluster: float = 0.50,
                   min_w: float = 40.0) -> tuple[list, list]:
    """Agrupa frames en pasos y los pasos en identidades por coseno del centroide."""
    frames, orden = data["frames"], data["orden"]
    pasos: list[dict] = []
    actual = None
    for i in orden:
        caras = [c for c in frames[i] if c["w"] >= min_w]
        if not caras:
            continue
        if actual is None or (i - actual["fin"]) > gap_frames:
            actual = {"ini": i, "fin": i, "caras": []}
            pasos.append(actual)
        actual["fin"] = i
        actual["caras"].extend(caras)

    for p in pasos:
        top = sorted(p["caras"], key=lambda c: c["q"], reverse=True)[:12]
        mat = np.vstack([c["emb"] for c in top])
        mean = mat.mean(axis=0)
        n = float(np.linalg.norm(mean))
        p["centroide"] = (mean / n) if n > 0 else None
        p["mejor_q"] = max((c["q"] for c in p["caras"]), default=0.0)
        p["n_caras"] = len(p["caras"])

    grupos: list[dict] = []
    previo = None
    for p in pasos:
        if p["centroide"] is None:
            p["grupo"] = -1
            continue
        asignado = -1
        # Misma persona que el paso anterior y con poca separación: mismo grupo aunque el
        # centroide salga algo distinto (el detector deja huecos dentro de una presencia).
        if previo is not None and previo["grupo"] >= 0 and \
                (p["ini"] - previo["fin"]) <= 2 * gap_frames:
            if float(grupos[previo["grupo"]]["centroide"] @ p["centroide"]) >= cluster - 0.1:
                asignado = previo["grupo"]
        for gi, g in enumerate(grupos):
            if asignado >= 0:
                break
            if float(g["centroide"] @ p["centroide"]) >= cluster:
                asignado = gi
                break
        if asignado < 0:
            grupos.append({"centroide": p["centroide"], "n": 0, "pasos": []})
            asignado = len(grupos) - 1
        grupos[asignado]["n"] += 1
        grupos[asignado]["pasos"].append(p)
        p["grupo"] = asignado
        previo = p
    return pasos, grupos


# --------------------------------------------------------------------------- políticas
def _politica(nombre: str, fps: float):
    from motor.core.stream_sampling import (
        StrategyAEveryN, StrategyDQuality, StrategyEWindowBest, defaults_from_env,
    )
    e = defaults_from_env()
    nombre = str(nombre)
    if nombre.upper() == "D":
        return StrategyDQuality(every=1, fps=fps,
                                min_good_quality=e["min_good_quality"],
                                quality_cooldown_s=e["quality_cooldown_s"])
    if nombre.upper().startswith("E"):
        _, _, arg = nombre.partition("@")
        return StrategyEWindowBest(window_s=float(arg or e["window_s"]), k=e["k"], fps=fps,
                                   min_good_quality=e["min_good_quality"],
                                   quality_cooldown_s=e["quality_cooldown_s"],
                                   min_candidate_quality=e["min_candidate_quality"])
    return StrategyAEveryN(every=int(nombre), fps=fps)


def evaluar(data: dict, pasos: list, nombre: str) -> dict:
    """Simula la política sobre las detecciones ya calculadas y la compara con la referencia."""
    frames = data["frames"]
    if not pasos:
        return {"politica": nombre, "pasos": 0}

    # El detector "caché" devuelve las caras del frame pedido (sin inferencia nueva).
    def detect(frame, roi=None):
        idx = int(getattr(frame, "idx", -1))
        out = []
        for c in frames.get(idx, []):
            out.append((tuple(c["bbox"]), c["q"], None))
        if roi is not None:
            x1, y1, x2, y2 = roi
            out = [o for o in out if o[0][0] >= x1 - 1 and o[0][1] >= y1 - 1
                   and o[0][2] <= x2 + 1 and o[0][3] <= y2 + 1]
        return out

    fps = 12.0
    pol = _politica(nombre, fps)
    elegidos: dict[int, dict] = {}
    for i, _ts, frame in read_frames(data["_clip"], decim=data["decim"]):
        res = pol.step(frame, i / max(1e-9, data.get("fps_src", 25.0) / data["decim"]), detect)
        for det in res.detections:
            bbox = det[0]
            for p in pasos:
                if not (p["ini"] <= i <= p["fin"]):
                    continue
                caras = [c for c in frames.get(i, [])
                         if abs(c["bbox"][0] - bbox[0]) < 2 and abs(c["bbox"][2] - bbox[2]) < 2]
                if not caras:
                    continue
                c = caras[0]
                if c["emb"] is None or p["centroide"] is None:
                    continue
                fid = float(c["emb"] @ p["centroide"])
                if fid > elegidos.get(id(p), {}).get("fid", -1):
                    elegidos[id(p)] = {"fid": fid, "q": c["q"], "frame": i,
                                       "emb": c["emb"]}
        # la referencia de "coste" son las llamadas reales al detector

    fids, aciertos, perdidos = [], 0, 0
    for p in pasos:
        e = elegidos.get(id(p))
        if e is None:
            perdidos += 1
            continue
        fids.append(e["fid"])
        # ¿la cara elegida sigue cayendo en el mismo grupo de identidad?
        mejor = max(range(len(pasos)), key=lambda k: float(pasos[k]["centroide"] @ e["emb"])
                    if pasos[k]["centroide"] is not None else -1)
        aciertos += int(pasos[mejor]["grupo"] == p["grupo"])
    n = len(pasos)
    return {
        "politica": nombre, "pasos": n,
        "fidelidad_mediana": round(statistics.median(fids), 3) if fids else 0.0,
        "fidelidad_p10": round(float(np.percentile(fids, 10)), 3) if fids else 0.0,
        "acierto_identidad": round(aciertos / n, 3) if n else 0.0,
        "perdidos_pct": round(100.0 * perdidos / n, 1) if n else 0.0,
        "inferencias": getattr(pol, "detector_calls", 0),
        "frames_evaluados": getattr(pol, "frames", 0),
        "inf_por_frame": round(getattr(pol, "detector_calls", 0)
                               / max(1, getattr(pol, "frames", 0)), 4),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", nargs="+", required=True)
    ap.add_argument("--fps-target", type=float, default=12.0)
    ap.add_argument("--policies", default="2,3,5,8,12,24,D,E@1.0")
    ap.add_argument("--det-size", type=int, default=1280)
    ap.add_argument("--cluster", type=float, default=0.50)
    ap.add_argument("--min-w", type=float, default=40.0)
    ap.add_argument("--max-clips", type=int, default=0)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    clips = []
    for pat in args.clips:
        clips.extend(sorted(glob.glob(pat)))
    if args.max_clips:
        clips = clips[:args.max_clips]
    if not clips:
        print("sin clips", file=sys.stderr)
        return 2

    politicas = [p.strip() for p in args.policies.split(",") if p.strip()]
    resultados = []
    for clip in clips:
        decim = decim_for(clip, args.fps_target)
        from motor.scripts.stream_bench.bench import clip_fps
        data = procesar_clip(clip, decim, det_size=args.det_size)
        data["_clip"] = clip
        data["fps_src"] = clip_fps(clip)
        pasos, grupos = pasos_y_grupos(data, cluster=args.cluster, min_w=args.min_w)
        print(f"{data['clip']}: {len(pasos)} pasos, {len(grupos)} identidades, "
              f"{data['segundos']}s de proceso", flush=True)
        if not pasos:
            continue
        for pol in politicas:
            r = evaluar(data, pasos, pol)
            r["clip"] = data["clip"]
            resultados.append(r)

    if not resultados:
        print("sin pasos válidos", file=sys.stderr)
        return 3

    agg: dict[str, list] = {}
    for r in resultados:
        agg.setdefault(r["politica"], []).append(r)
    resumen = []
    for pol, rows in agg.items():
        resumen.append({
            "politica": pol,
            "clips": len(rows),
            "pasos": sum(r["pasos"] for r in rows),
            "fidelidad_mediana": round(float(np.median([r["fidelidad_mediana"]
                                                        for r in rows])), 3),
            "fidelidad_p10": round(float(np.median([r["fidelidad_p10"] for r in rows])), 3),
            "acierto_identidad": round(float(np.mean([r["acierto_identidad"]
                                                      for r in rows])), 3),
            "perdidos_pct": round(float(np.mean([r["perdidos_pct"] for r in rows])), 1),
            "inf_por_frame": round(float(np.mean([r["inf_por_frame"] for r in rows])), 4),
            "ahorro": round(1.0 / max(1e-9, float(np.mean([r["inf_por_frame"]
                                                           for r in rows]))), 1),
        })
    resumen.sort(key=lambda r: r["inf_por_frame"])

    print()
    print(f"{'política':10s} {'pasos':>6} {'fidel':>6} {'fid_p10':>8} {'ident':>6} "
          f"{'perd%':>6} {'ahorro':>7}")
    for r in resumen:
        print(f"{r['politica']:10s} {r['pasos']:6d} {r['fidelidad_mediana']:6.3f} "
              f"{r['fidelidad_p10']:8.3f} {r['acierto_identidad']:6.3f} "
              f"{r['perdidos_pct']:6.1f} {r['ahorro']:6.1f}x")

    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"clips": [os.path.basename(c) for c in clips],
                       "detalle": resultados, "resumen": resumen}, fh,
                      indent=2, ensure_ascii=False)
        print(f"resultados -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
