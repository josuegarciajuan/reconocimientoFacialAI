#!/usr/bin/env python3
"""Lector en sombra en directo — motor/scripts/stream_bench/live_shadow.py

Prueba en TIEMPO REAL, sobre el stream de una o varias cámaras, la política candidata de
muestreo (A@N, D o E) con el detector de producción (`RetinaFace@1280` + `ArcFace`) y el
matching contra una galería JSON. No escribe en BD/galería ni en `motor/videos`: solo JSONL
en `motor/sandbox_stream/live/`.

Sirve para responder a la pregunta que el replay offline no puede: ¿cabe en CPU en tiempo
real, cuántas inferencias/s gasta y te identifica al pasar?

Galería (JSON):
    [{"person_id": 1, "label": "josue", "embedding": [ ...512 floats... ]}, ...]

Salida JSONL por evento:
    {"t": "...", "cam": "17", "ev": "face", "score": 0.71, "label": "josue",
     "confirmed": true, "ms_inf": 812, "q": 0.63, "politica": "A@5"}
    {"t": "...", "cam": "17", "ev": "status", "frames": 900, "inf": 45,
     "inf_s": 0.5, "cpu_pct": 78.0}

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.live_shadow \
        --camaras 14,17,19 --galeria motor/sandbox_stream/galeria_josue.json \
        --politica A@5 --minutes 30 --until 19:00 --nice 10 --cpus 5-9
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
_stop = threading.Event()


def camaras_desde_casa(filtro: set[str] | None = None) -> list[dict]:
    try:
        r = subprocess.run(["php", os.path.join(PROYECTO, "ws.php"),
                            "listado_camaras_bench"],
                           capture_output=True, text=True, timeout=30, cwd=PROYECTO)
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        return []
    return [c for c in data
            if (not filtro or str(c.get("cam")) in filtro)
            and str(c.get("url_conexion", "")).lower().startswith("rtsp://")]


class Gallery:
    """Galería en memoria: vectores L2-normalizados y umbrales de matching."""

    def __init__(self, path: str | None, min_score: float = 0.45, min_margin: float = 0.08):
        self.labels: list[str] = []
        self.matrix = np.zeros((0, 512), dtype=np.float32)
        self.min_score = float(min_score)
        self.min_margin = float(min_margin)
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            vecs, labels = [], []
            for p in data:
                emb = p.get("embedding")
                if not emb:
                    continue
                v = np.asarray(emb, dtype=np.float32)
                n = float(np.linalg.norm(v))
                if n > 0:
                    vecs.append(v / n)
                    labels.append(str(p.get("label") or p.get("person_id")))
            if vecs:
                self.matrix = np.vstack(vecs)
                self.labels = labels

    def match(self, embedding) -> tuple[str | None, float, float]:
        if not self.labels or embedding is None:
            return None, 0.0, 0.0
        v = np.asarray(embedding, dtype=np.float32)
        n = float(np.linalg.norm(v))
        if n <= 0:
            return None, 0.0, 0.0
        sims = self.matrix @ (v / n)
        order = np.argsort(sims)[::-1]
        best = float(sims[order[0]])
        second = float(sims[order[1]]) if len(order) > 1 else 0.0
        label = self.labels[int(order[0])] if best >= self.min_score else None
        margin = best - second
        return label, best, margin


def _politica_cfg(nombre: str, fps: float):
    from motor.core.stream_sampling import defaults_from_env
    e = defaults_from_env()
    base, _, arg = nombre.partition("@")
    if base.upper() == "A":
        from motor.core.stream_sampling import StrategyAEveryN
        return StrategyAEveryN(every=int(arg or 2), fps=fps)
    if base.upper() == "D":
        from motor.core.stream_sampling import StrategyDQuality
        return StrategyDQuality(every=1, fps=fps,
                                min_good_quality=e["min_good_quality"],
                                quality_cooldown_s=e["quality_cooldown_s"])
    if base.upper() == "E":
        from motor.core.stream_sampling import StrategyEWindowBest
        return StrategyEWindowBest(window_s=float(arg or e["window_s"]), k=e["k"], fps=fps,
                                   min_good_quality=e["min_good_quality"],
                                   quality_cooldown_s=e["quality_cooldown_s"],
                                   min_candidate_quality=e["min_candidate_quality"])
    raise SystemExit(f"política desconocida: {nombre}")


class ShadowCamera(threading.Thread):
    """Lee una cámara, aplica la política y mide identidad/inferencia en tiempo real."""

    def __init__(self, cam: dict, galeria: Gallery, salida, hasta: float,
                 politica: str, det_size: int = 1280, sharp_ref: float = 200.0,
                 fps_max: float = 12.0):
        super().__init__(daemon=True, name=f"shadow-{cam['cam']}")
        self.cam = cam
        self.cam_id = str(cam["cam"])
        self.galeria = galeria
        self.salida = salida
        self.hasta = hasta
        self.politica_nombre = politica
        self.det_size = int(det_size)
        self.sharp_ref = float(sharp_ref)
        self.fps = float(min(fps_max, cam.get("fps") or 12))
        self.sleep_s = 1.0 / max(1.0, self.fps)
        self.strategy = _politica_cfg(politica, self.fps)
        self.frames = 0
        self.inferencias = 0
        self.ms_total = 0.0
        self.identificados = 0
        self.t0 = time.time()

    def _log(self, **kw):
        kw.update({"t": datetime.now().isoformat(timespec="seconds"), "cam": self.cam_id,
                   "politica": self.politica_nombre})
        self.salida(kw)

    def _detect(self, frame):
        """Detector real con ROI opcional (contrato de stream_sampling)."""
        from motor.core.model import analyze
        from motor.core.quality import face_sharpness

        def _det(img, roi=None):
            a = np.asarray(img)
            ox = oy = 0
            if roi is not None:
                x1, y1, x2, y2 = roi
                ox, oy = int(x1), int(y1)
                a = a[oy:int(y2), ox:int(x2)]
                if a.size == 0:
                    return []
            t0 = time.time()
            faces = analyze(a, det_size=(self.det_size, self.det_size), min_score=0.35)
            dt = (time.time() - t0) * 1000.0
            self.inferencias += 1
            self.ms_total += dt
            out = []
            for f in faces:
                x1, y1, x2, y2 = f.bbox
                out.append(((x1 + ox, y1 + oy, x2 + ox, y2 + oy),
                            min(1.0, face_sharpness(a, f) / self.sharp_ref),
                            getattr(f, "kps", None), dt,
                            getattr(f, "embedding", None)))
            return out

        return _det

    def run(self) -> None:
        import cv2

        # No se toca OPENCV_FFMPEG_CAPTURE_OPTIONS global: contaminaría otros procesos del
        # motor en la misma máquina (y los tests). El buffer bajo se pide por captura.
        ultimo_status = time.time()
        while not _stop.is_set() and time.time() < self.hasta:
            cap = cv2.VideoCapture(self.cam["url_conexion"])
            if not cap.isOpened():
                self._log(ev="error", detalle="stream no disponible")
                time.sleep(5)
                continue
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:  # noqa: BLE001
                pass
            fallos = 0
            while not _stop.is_set() and time.time() < self.hasta:
                time.sleep(self.sleep_s)
                ok, frame = cap.read()
                if not ok or frame is None:
                    fallos += 1
                    if fallos > 20:
                        self._log(ev="reconexion", fallos=fallos)
                        break
                    continue
                fallos = 0
                self.frames += 1
                ts = self.frames / self.fps
                res = self.strategy.step(frame, ts, self._detect(frame))
                # Cada detección trae (bbox, q, kps, ms, embedding): se identifica aquí,
                # no en la estrategia, para no acoplar el muestreo al matching.
                for det in res.detections:
                    if len(det) < 5 or det[4] is None:
                        continue
                    label, score, margin = self.galeria.match(det[4])
                    confirmado = (label is not None
                                  and score >= self.galeria.min_score
                                  and margin >= self.galeria.min_margin)
                    if confirmado:
                        self.identificados += 1
                    self._log(ev="face", label=label, score=round(score, 3),
                              margin=round(margin, 3), confirmado=bool(confirmado),
                              q=round(float(det[1]), 3), ms_inf=round(float(det[3]), 1),
                              bbox=[int(v) for v in det[0]])
                if time.time() - ultimo_status >= 30:
                    ultimo_status = time.time()
                    cpu = _cpu_pct()
                    self._log(ev="status", frames=self.frames, inf=self.inferencias,
                              inf_s=round(self.inferencias / max(1e-9, time.time() - self.t0), 2),
                              ms_medio=round(self.ms_total / max(1, self.inferencias), 1),
                              cpu_pct=cpu, identificados=self.identificados)
            cap.release()
        self._log(ev="fin", frames=self.frames, inf=self.inferencias,
                  ms_medio=round(self.ms_total / max(1, self.inferencias), 1),
                  identificados=self.identificados)


def _cpu_pct() -> float:
    try:
        with open("/proc/loadavg") as fh:
            return float(fh.read().split()[0]) * 100.0 / max(1, os.cpu_count() or 1)
    except (OSError, ValueError):
        return 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--camaras", default=None)
    ap.add_argument("--galeria", default=None)
    ap.add_argument("--politica", default="A@5")
    ap.add_argument("--minutes", type=float, default=30.0)
    ap.add_argument("--until", default=None)
    ap.add_argument("--out", default=os.path.join(PROYECTO, "motor/sandbox_stream/live/shadow.jsonl"))
    ap.add_argument("--det-size", type=int, default=1280)
    ap.add_argument("--sharp-ref", type=float, default=200.0)
    ap.add_argument("--fps-max", type=float, default=12.0)
    ap.add_argument("--nice", type=int, default=10)
    ap.add_argument("--cpus", default=None)
    args = ap.parse_args()

    if args.nice:
        try:
            os.nice(args.nice)
        except OSError:
            pass
    if args.cpus:
        try:
            a, _, b = args.cpus.partition("-")
            os.sched_setaffinity(0, set(range(int(a), int(b or a) + 1)))
        except (OSError, ValueError):
            pass

    filtro = {c.strip() for c in args.camaras.split(",")} if args.camaras else None
    camaras = camaras_desde_casa(filtro)
    if not camaras:
        print("sin cámaras disponibles", file=sys.stderr)
        return 2
    galeria = Gallery(args.galeria)
    if not galeria.labels:
        print("AVISO: galería vacía: se mide coste/latencia, no identidad", file=sys.stderr)

    hasta = time.time() + args.minutes * 60
    if args.until:
        hh, _, mm = args.until.partition(":")
        hoy = datetime.now().replace(hour=int(hh), minute=int(mm or 0), second=0,
                                     microsecond=0)
        hasta = min(hasta, hoy.timestamp())

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    fh = open(args.out, "a", encoding="utf-8")
    lock = threading.Lock()

    def salida(ev: dict) -> None:
        with lock:
            fh.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
            fh.flush()

    def _sig(*_a):
        _stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    hilos = [ShadowCamera(c, galeria, salida, hasta, args.politica,
                          det_size=args.det_size, sharp_ref=args.sharp_ref,
                          fps_max=args.fps_max) for c in camaras]
    print(f"sombra: {len(hilos)} cámaras, política {args.politica}, "
          f"hasta {datetime.fromtimestamp(hasta):%H:%M:%S}, salida {args.out}", flush=True)
    for h in hilos:
        h.start()
    while any(h.is_alive() for h in hilos) and not _stop.is_set():
        time.sleep(2)
    _stop.set()
    for h in hilos:
        h.join(timeout=10)
    resumen = {"ev": "resumen", "politica": args.politica, "camaras": len(hilos),
               "frames": sum(h.frames for h in hilos),
               "inferencias": sum(h.inferencias for h in hilos),
               "ms_medio": round(sum(h.ms_total for h in hilos)
                                 / max(1, sum(h.inferencias for h in hilos)), 1),
               "identificados": sum(h.identificados for h in hilos),
               "por_camara": {h.cam_id: {"frames": h.frames, "inf": h.inferencias}
                              for h in hilos}}
    salida(resumen)
    fh.close()
    print(json.dumps(resumen, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
