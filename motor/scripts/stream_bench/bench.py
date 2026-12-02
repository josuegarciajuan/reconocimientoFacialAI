#!/usr/bin/env python3
"""Replay offline del banco y comparación de estrategias — motor/scripts/stream_bench/bench.py

Uso típico:

    # 1) Referencia automática (face_every=1) para todos los clips del manifest
    motor/venv/bin/python -m motor.scripts.stream_bench.bench --manifest motor/sandbox_stream/banco/manifest.json --reference

    # 2) Comparar estrategias contra la referencia
    motor/venv/bin/python -m motor.scripts.stream_bench.bench --manifest motor/sandbox_stream/banco/manifest.json \
        --strategies A@2 A@1 B C@10 D E --out /tmp/stream_bench.json

Métricas:
- `passes`: segmentos de presencia de una persona en el clip (se cortan si pasan
  `gap_s` segundos sin cara). La verdad es la referencia automática.
- `recall_paso`: fracción de pases en los que la estrategia encuentra alguna cara
  emparejable (IoU >= `iou_match`) con el mismo instante.
- `calidad_relativa`: mediana de calidad(cara elegida) / calidad(mejor cara del pase),
  medida en `face_sharpness` normalizada (`RF_BENCH_SHARP_REF`, default 200).
- `cruces`: pendiente de integrar cuando el detector de cruces corra en el mismo replay
  (F3); en este replay se mide solo la parte de caras.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field

import cv2  # noqa: E402
import numpy as np  # noqa: E402

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

from motor.core.face_tracker import iou  # noqa: E402
from motor.core.stream_sampling import (  # noqa: E402
    StrategyAEveryN, StrategyBTwoStage, StrategyCTracked, StrategyDQuality,
    StrategyEWindowBest, as_array,
)


# --------------------------------------------------------------------------- datos
@dataclass
class Pass:
    """Una presencia de persona en el clip (verdad de referencia)."""
    start_frame: int
    end_frame: int
    best_quality: float = 0.0
    best_frame: int = -1
    detections: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class ClipReference:
    clip: str
    fps: float
    frames: int
    width: int
    height: int
    passes: list = field(default_factory=list)
    # frame_idx -> lista de bbox de referencia (verdad para el emparejamiento por IoU)
    boxes: dict = field(default_factory=dict)
    eval_seconds: float = 0.0

    def as_dict(self) -> dict:
        return {
            "clip": self.clip, "fps": self.fps, "frames": self.frames,
            "width": self.width, "height": self.height,
            "passes": [p.as_dict() if isinstance(p, Pass) else p for p in self.passes],
            "boxes": {str(k): [list(map(float, b)) for b in v] for k, v in self.boxes.items()},
            "eval_seconds": round(self.eval_seconds, 2),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ClipReference":
        return cls(clip=d["clip"], fps=d["fps"], frames=d["frames"],
                   width=d.get("width", 0), height=d.get("height", 0),
                   passes=[Pass(**p) for p in d.get("passes", [])],
                   boxes={int(k): [tuple(map(float, b)) for b in v]
                          for k, v in d.get("boxes", {}).items()},
                   eval_seconds=d.get("eval_seconds", 0.0))


class IdxFrame(np.ndarray):
    """Frame con su índice y su timestamp, para detectores cacheados."""

    def __new__(cls, arr, idx=0, ts=0.0):
        obj = np.asarray(arr).view(cls)
        obj.idx = int(idx)
        obj.ts = float(ts)
        return obj

    def __array_finalize__(self, obj):
        if obj is None:
            return
        self.idx = getattr(obj, "idx", 0)
        self.ts = getattr(obj, "ts", 0.0)

    __array_priority__ = -1000

    def __array_wrap__(self, out_arr, context=None, return_scalar=False):
        return np.asarray(out_arr)


def read_frames(clip_path: str, decim: int = 1):
    """Itera (idx, ts, frame). `decim>1` descarta frames para igualar el fps del motor.

    El motor graba a ~12 fps aunque la cámara emita a 25. Medir con los frames del motor
    es lo que hace comparables las políticas (`face_every=N` es N frames DEL MOTOR).
    El índice devuelto es el del frame ORIGINAL, para casar con la caché de detecciones.
    """
    cap = cv2.VideoCapture(clip_path)
    if not cap.isOpened():
        raise SystemExit(f"no se puede abrir {clip_path}")
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 10.0)
    i = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if decim <= 1 or i % decim == 0:
            yield i, i / fps, IdxFrame(frame, i, i / fps)
        i += 1
    cap.release()


class CachedDetector:
    """Detector que sirve las detecciones ya calculadas de cada frame del clip.

    Permite evaluar decenas de políticas de muestreo en segundos: la inferencia se paga
    una sola vez (ver `build_detection_cache`). Respeta `roi` filtrando por contención y
    usa `.idx` del frame cuando la estrategia evalúa un candidato anterior a la ventana.
    """

    def __init__(self, entries: dict, size: int | str = 1280):
        self.entries = {int(k): v for k, v in entries.items()}
        self.size = str(size)
        self.current = -1
        self.calls = 0

    def __call__(self, frame, roi=None):
        self.calls += 1
        idx = int(getattr(frame, "idx", self.current))
        boxes = self.entries.get(idx) or []
        if roi is not None:
            x1, y1, x2, y2 = (float(v) for v in roi)
            boxes = [b for b in boxes
                     if b[0][0] >= x1 - 1 and b[0][1] >= y1 - 1
                     and b[0][2] <= x2 + 1 and b[0][3] <= y2 + 1]
        return [(tuple(b[0]), b[1], b[2] if len(b) > 2 else None) for b in boxes]


def build_detection_cache(clip_path: str, det_size: int = 1280,
                          detector=None, sharp_ref: float = 200.0,
                          decim: int = 1) -> dict:
    """Una pasada de inferencia por frame; guarda cajas y calidad para el replay."""
    det = detector or RealDetector(det_size=det_size, sharp_ref=sharp_ref)
    entries = {}
    for i, ts, frame in read_frames(clip_path, decim=decim):
        dets = det(frame)
        if dets:
            entries[str(i)] = [[[float(v) for v in d[0]], float(d[1]),
                                None if d[2] is None else
                                [[float(p[0]), float(p[1])] for p in d[2]]] for d in dets]
    return entries


# --------------------------------------------------------------------------- detectores
class RealDetector:
    """Detector de producción: RetinaFace+ArcFace vía `motor.core.model.analyze`.

    `det_size` 1280 es la línea base; 640 se usa como puerta barata (estrategia B).
    La calidad de la cara se mide con `face_sharpness` sobre el crop, normalizada.
    """

    def __init__(self, det_size: int = 1280, min_score: float = 0.3, sharp_ref: float = 200.0):
        from motor.core.model import analyze  # import perezoso: carga ONNX
        self._analyze = analyze
        self.det_size = int(det_size)
        self.min_score = float(min_score)
        self.sharp_ref = float(max(1.0, sharp_ref))

    def __call__(self, frame, roi=None):
        from motor.core.quality import face_sharpness
        img = as_array(frame)
        ox, oy = 0, 0
        if roi is not None:
            x1, y1, x2, y2 = roi
            ox, oy = int(x1), int(y1)
            img = img[oy:int(y2), ox:int(x2)]
            if img.size == 0:
                return []
        faces = self._analyze(img, det_size=(self.det_size, self.det_size),
                              min_score=self.min_score)
        out = []
        for f in faces:
            x1, y1, x2, y2 = f.bbox
            bbox = (x1 + ox, y1 + oy, x2 + ox, y2 + oy)
            q = min(1.0, face_sharpness(img, f) / self.sharp_ref)
            out.append((bbox, q, getattr(f, "kps", None)))
        return out


# --------------------------------------------------------------------------- referencia
def build_reference(clip_path: str, gap_s: float = 1.0, detector=None,
                    cache: dict | None = None, sharp_ref: float = 200.0,
                    decim: int = 1, **det_kw) -> ClipReference:
    """Verdad automática: `detector` en TODOS los frames agrupado en pases.

    La calidad de cada cara se mide SIEMPRE con `_face_quality` sobre el frame elegido, no
    con la que devuelva el detector: así la referencia y las estrategias usan la misma vara
    y el ratio elegida/mejor es comparable.
    """
    if detector is None and cache is not None:
        detector = CachedDetector(cache, det_kw.get("det_size", 1280))
    det = detector or RealDetector(**det_kw, sharp_ref=sharp_ref)
    t0 = time.time()
    fps, frames_n, w, h = 10.0, 0, 0, 0
    open_passes: list[Pass] = []
    finished: list[Pass] = []
    boxes: dict[int, list] = {}
    last_face_frame = -10 ** 9
    gap_frames = max(1, int(gap_s * 10))
    for i, _ts, frame in read_frames(clip_path, decim=decim):
        frames_n += 1
        h, w = frame.shape[:2]
        if frames_n == 1:
            cap = cv2.VideoCapture(clip_path)
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 10.0)
            cap.release()
            gap_frames = max(1, int(gap_s * fps))
        dets = det(frame)
        if dets:
            boxes[i] = [d[0] for d in dets]
            if not open_passes or (i - last_face_frame) > gap_frames:
                open_passes.append(Pass(start_frame=i, end_frame=i))
            p = open_passes[-1]
            p.end_frame = i
            p.detections += len(dets)
            for d in dets:
                q = _face_quality(frame, d[0], sharp_ref)
                if q >= p.best_quality:
                    p.best_quality, p.best_frame = q, i
            last_face_frame = i
        # cierra pases inactivos
        while len(open_passes) > 1 and (i - open_passes[0].end_frame) > gap_frames:
            finished.append(open_passes.pop(0))
    finished.extend(open_passes)
    return ClipReference(clip=os.path.basename(clip_path), fps=fps, frames=frames_n,
                         width=w, height=h, passes=finished, boxes=boxes,
                         eval_seconds=time.time() - t0)


# --------------------------------------------------------------------------- replay
def _face_quality(frame, bbox, sharp_ref: float = 200.0) -> float:
    """Calidad del crop (nitidez normalizada), medida en el frame elegido."""
    x1, y1, x2, y2 = (int(v) for v in bbox)
    h, w = frame.shape[:2]
    crop = frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
    if crop.size == 0:
        return 0.0
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    # Sin recorte a 1.0: el ratio elegida/mejor sí debe discriminar aunque la cara sea
    # muy nítida; el ratio se satura a 1 en el agregado.
    return float(cv2.Laplacian(gray, cv2.CV_64F).var() / max(1.0, sharp_ref))


def make_strategy(name: str, fps: float, env: dict | None = None):
    """`A@2`, `B`, `C@10`, `D`, `E` -> instancia de la estrategia."""
    from motor.core.stream_sampling import defaults_from_env

    e = dict(defaults_from_env())
    if env:
        e.update(env)
    base, _, arg = name.partition("@")
    arg = arg or ""
    if base.upper() == "A":
        return StrategyAEveryN(every=int(arg or 2), fps=fps)
    if base.upper() == "B":
        return StrategyBTwoStage(every=int(arg or 1), fps=fps)
    if base.upper() == "C":
        return StrategyCTracked(every=int(arg or 10), fps=fps)
    if base.upper() == "D":
        return StrategyDQuality(every=int(arg or 1), fps=fps,
                                min_good_quality=e["min_good_quality"],
                                quality_cooldown_s=e["quality_cooldown_s"])
    if base.upper() == "E":
        return StrategyEWindowBest(window_s=float(arg or e["window_s"]), k=e["k"], fps=fps,
                                   min_good_quality=e["min_good_quality"],
                                   quality_cooldown_s=e["quality_cooldown_s"],
                                   min_candidate_quality=e["min_candidate_quality"])
    raise SystemExit(f"estrategia desconocida: {name}")


def replay(clip_path: str, ref: ClipReference, strategy_name: str,
           cheap_det_size: int = 640, sharp_ref: float = 200.0,
           detector=None, cheap_detector=None, cache: dict | None = None,
           cheap_cache: dict | None = None, decim: int = 1) -> dict:
    """Ejecuta UNA estrategia sobre el clip y la compara con la referencia."""
    if detector is None and cache is not None:
        detector = CachedDetector(cache, 1280)
    det = detector or RealDetector(det_size=1280, sharp_ref=sharp_ref)
    if cheap_detector is None and cheap_cache is not None:
        cheap_detector = CachedDetector(cheap_cache, cheap_det_size)
    cheap = cheap_detector or (det if cache is not None else None) or \
        RealDetector(det_size=cheap_det_size, sharp_ref=sharp_ref)
    strategy = make_strategy(strategy_name, ref.fps)
    hits: dict[int, float] = {}          # pass_idx -> mejor calidad emparejada
    all_frames = 0
    t0 = time.time()
    ref_boxes = ref.boxes
    for i, ts, frame in read_frames(clip_path, decim=decim):
        all_frames += 1
        res = strategy.step(frame, ts, det, cheap_detect=cheap)
        truth_boxes = ref_boxes.get(i) or []
        for det_item in res.detections:
            bbox = det_item[0]
            if not any(iou(bbox, b) >= 0.5 for b in truth_boxes):
                continue
            # Calidad honesta: se mide sobre el frame realmente elegido, no la que
            # proponga la estrategia (que no puede conocer la cara antes de detectar).
            q = _face_quality(frame, bbox)
            for pi, p in enumerate(ref.passes):
                if p.start_frame <= i <= p.end_frame:
                    if q > hits.get(pi, 0.0):
                        hits[pi] = q
    all_calls = strategy.detector_calls
    ratio = []
    for pi, p in enumerate(ref.passes):
        if pi in hits and p.best_quality > 0:
            ratio.append(min(1.0, hits[pi] / p.best_quality))
    return {
        "strategy": strategy_name,
        "clip": ref.clip,
        "passes": len(ref.passes),
        "passes_hit": len(hits),
        "recall_paso": (len(hits) / len(ref.passes)) if ref.passes else 1.0,
        "calidad_relativa_mediana": statistics.median(ratio) if ratio else 0.0,
        "calidad_relativa_min": min(ratio) if ratio else 0.0,
        "inferencias": all_calls,
        "frames": all_frames,
        "inferencias_por_frame": (all_calls / all_frames) if all_frames else 0.0,
        "face_every_equivalente": (all_frames / all_calls) if all_calls else float("inf"),
        "replay_seconds": round(time.time() - t0, 2),
    }



def clip_fps(clip_path: str) -> float:
    cap = cv2.VideoCapture(clip_path)
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 12.0)
    cap.release()
    return fps


def decim_for(clip_path: str, fps_target: float = 12.0) -> int:
    """Factor de decimación para llevar el clip al fps del motor (0/None = sin decimar)."""
    if not fps_target or fps_target <= 0:
        return 1
    return max(1, int(round(clip_fps(clip_path) / float(fps_target))))


def cache_path(clip_path: str, det_size: int = 1280, sharp_ref: float = 200.0,
               decim: int = 1) -> str:
    stem = os.path.splitext(os.path.basename(clip_path))[0]
    d = os.path.join(os.path.dirname(os.path.abspath(clip_path)), ".detcache")
    suf = f"_d{int(decim)}" if decim and decim > 1 else ""
    return os.path.join(d, f"{stem}_det{int(det_size)}_q{int(sharp_ref)}{suf}.json")


def load_cache(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)["frames"]


def save_cache(path: str, clip: str, entries: dict, det_size: int) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"clip": clip, "det_size": det_size, "frames": entries}, fh)


def summarize(replays: list[dict]) -> list[dict]:
    """Agrega por estrategia: media de recall y calidad, suma de inferencias."""
    by: dict[str, list[dict]] = {}
    for r in replays:
        by.setdefault(r["strategy"], []).append(r)
    out = []
    for name, rows in sorted(by.items()):
        n = len(rows)
        frames = sum(r["frames"] for r in rows)
        calls = sum(r["inferencias"] for r in rows)
        out.append({
            "strategy": name,
            "clips": n,
            "recall_paso_medio": round(sum(r["recall_paso"] for r in rows) / n, 4),
            "calidad_relativa_mediana": round(statistics.median(
                [r["calidad_relativa_mediana"] for r in rows]), 4),
            "calidad_relativa_min": round(min(r["calidad_relativa_min"] for r in rows), 4),
            "inferencias": calls,
            "frames": frames,
            "face_every_equivalente": round(frames / calls, 2) if calls else None,
            "inferencias_por_frame": round(calls / frames, 5) if frames else None,
        })
    return out


def decide_gate(summary: list[dict], baseline: str = "A@2",
                min_recall: float = 0.98, min_quality: float = 0.95,
                min_reduction: float = 4.0) -> dict:
    """Aplica el criterio de la spec 26: recall >= 98 %, calidad >= 0,95 y 4x menos."""
    base = next((s for s in summary if s["strategy"] == baseline), None)
    if base is None:
        return {"ok": False, "reason": f"falta la línea base {baseline}"}
    passing = []
    for s in summary:
        if s["strategy"] == baseline or not s["inferencias"] or not base["inferencias"]:
            continue
        ok = (s["recall_paso_medio"] >= min_recall * base["recall_paso_medio"]
              and s["calidad_relativa_mediana"] >= min_quality
              and s["inferencias"] * min_reduction <= base["inferencias"])
        if ok:
            passing.append(s["strategy"])
    return {"ok": bool(passing), "passing": passing, "baseline": base}


# --------------------------------------------------------------------------- CLI
def _manifest_clips(manifest_path: str) -> list[str]:
    mp = os.path.abspath(manifest_path)
    base = os.path.dirname(mp)
    with open(mp, encoding="utf-8") as fh:
        data = json.load(fh)
    clips = data["clips"] if isinstance(data, dict) else data
    return [c if os.path.isabs(c) else os.path.join(base, c) for c in clips]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--reference", action="store_true", help="genera referencia automática")
    ap.add_argument("--ref-out", default=None)
    ap.add_argument("--ref-in", default=None)
    ap.add_argument("--strategies", nargs="*", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--sweep", action="store_true",
                    help="barrido F2b: A@2 A@1 A@3 A@5 A@8 A@25 C@10 D E@0.5 E@1.0")
    ap.add_argument("--baseline", default="A@2")
    ap.add_argument("--gap-s", type=float, default=1.0)
    ap.add_argument("--det-size", type=int, default=1280)
    ap.add_argument("--sharp-ref", type=float, default=200.0)
    ap.add_argument("--cheap-det-size", type=int, default=640)
    ap.add_argument("--fps-target", type=float, default=12.0,
                    help="fps objetivo (el motor graba a ~12); 0 = frames originales")
    ap.add_argument("--no-cache", action="store_true",
                    help="no usar caché de detecciones (recalcula; lento)")
    args = ap.parse_args()

    if args.sweep:
        strategies = ["A@2", "A@1", "A@3", "A@5", "A@8", "A@25", "C@10", "D", "E@0.5",
                      "E@1.0"]
    else:
        strategies = args.strategies or ["A@2", "A@5", "C@10", "D", "E@1.0"]
    needs_cheap = any(s.upper().startswith("B") for s in strategies)

    clips = _manifest_clips(args.manifest)
    results = {"clips": [], "replays": []}

    def _cache_for(clip: str, size: int, decim: int = 1) -> dict | None:
        if args.no_cache:
            return None
        path = cache_path(clip, size, args.sharp_ref, decim)
        data = load_cache(path)
        if data is not None:
            print(f"  caché det@{size}: {os.path.basename(path)}")
            return data
        t0 = time.time()
        print(f"  cacheando det@{size} de {os.path.basename(clip)}…", flush=True)
        data = build_detection_cache(clip, det_size=size, sharp_ref=args.sharp_ref,
                                     decim=decim)
        save_cache(path, os.path.basename(clip), data, size)
        print(f"  caché det@{size} lista en {time.time() - t0:.0f}s "
              f"({len(data)} frames con cara)", flush=True)
        return data

    refs: dict[str, ClipReference] = {}
    if args.reference:
        ref_path_out = args.ref_out or os.path.join(
            os.path.dirname(os.path.abspath(args.manifest)), "reference.json")
        refs = {}
        for clip in clips:
            decim = decim_for(clip, args.fps_target)
            if decim > 1:
                print(f"  decimando 1/{decim} para igualar {args.fps_target:.0f} fps")
            cache = _cache_for(clip, args.det_size, decim)
            ref = build_reference(clip, gap_s=args.gap_s, det_size=args.det_size,
                                  sharp_ref=args.sharp_ref, cache=cache, decim=decim)
            refs[ref.clip] = ref
            print(f"  {ref.clip}: {len(ref.passes)} pasos, {ref.frames} frames")
        payload = {"clips": [r.as_dict() for r in refs.values()]}
        with open(ref_path_out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        print(f"referencia -> {ref_path_out}")
        results["clips"] = payload["clips"]
    else:
        ref_path = args.ref_in or os.path.join(
            os.path.dirname(os.path.abspath(args.manifest)), "reference.json")
        with open(ref_path, encoding="utf-8") as fh:
            results["clips"] = json.load(fh)["clips"]
        refs = {r["clip"]: ClipReference.from_dict(r) for r in results["clips"]}

    for clip in clips:
        ref = refs.get(os.path.basename(clip))
        if ref is None:
            print(f"sin referencia para {clip}: se omite")
            continue
        if not ref.boxes:
            print(f"{os.path.basename(clip)}: referencia sin cajas (¿antigua?); se omite")
            continue
        decim = decim_for(clip, args.fps_target)
        cache = _cache_for(clip, args.det_size, decim) if not args.no_cache else None
        cheap_cache = (_cache_for(clip, args.cheap_det_size, decim)
                       if needs_cheap else None)
        for name in strategies:
            r = replay(clip, ref, name, sharp_ref=args.sharp_ref, cache=cache,
                       cheap_cache=cheap_cache, cheap_det_size=args.cheap_det_size,
                       decim=decim)
            results["replays"].append(r)
            print(f"{os.path.basename(clip):32s} {name:8s} "
                  f"recall={r['recall_paso']:.2f} cal={r['calidad_relativa_mediana']:.2f} "
                  f"inf/cara={r['face_every_equivalente']:.1f}x", flush=True)

    if results["replays"]:
        summary = summarize(results["replays"])
        results["summary"] = summary
        results["gate"] = decide_gate(summary, baseline=args.baseline)
        print()
        print(f"{'estrategia':12s} {'clips':>5} {'recall':>7} {'calidad':>8} {'inf/frame':>10}")
        for s in summary:
            print(f"{s['strategy']:12s} {s['clips']:5d} {s['recall_paso_medio']:7.3f} "
                  f"{s['calidad_relativa_mediana']:8.3f} {s['inferencias_por_frame'] or 0:10.4f}")
        g = results["gate"]
        print(f"gate spec 26 vs {g.get('baseline', {}).get('strategy')}: "
              f"{'PASA ' + ','.join(g.get('passing', [])) if g.get('ok') else 'NO PASA'}"
              + (f" ({g.get('reason')})" if g.get("reason") else ""))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2, ensure_ascii=False)
        print(f"resultados -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
