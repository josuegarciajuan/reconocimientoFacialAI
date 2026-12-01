#!/usr/bin/env python3
"""Sonda en directo de demanda de clips — motor/scripts/stream_bench/live_probe.py

Lee el RTSP de cada cámara en vivo (un `cv2.VideoCapture` por cámara, igual que
`guarda_movimientosV3.py`), aplica el detector de movimiento con los parámetros REALES de la
BD y registra cuándo el motor habría abierto y cerrado cada clip. **No guarda vídeo**: sirve
para medir la demanda real (clips/hora y duración) sin llenar el disco ni tocar la cola.

Salida JSONL (una línea por evento, más un latido cada `--status-s`):

    {"t": "2026-12-01T17:40:03", "cam": "14", "evento": "motion_start"}
    {"t": "...", "cam": "14", "evento": "motion_end", "dur_s": 12.4, "frames": 310}
    {"t": "...", "cam": "14", "evento": "status", "frames": 1200, "fps_lectura": 11.8,
     "clips": 3, "segundos_video": 37.2}

Uso:
    # Todas las cámaras activas, hasta las 19:00 o `--minutes`
    motor/venv/bin/python -m motor.scripts.stream_bench.live_probe --minutes 70 \
        --out /root/reconocimientoFacial/motor/sandbox_stream/live/probe.jsonl \
        --until 19:00 --nice 10

    # Solo algunas cámaras
    ... --camaras 14,17,19,22
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))

_stop = threading.Event()


# --------------------------------------------------------------------------- cámaras
def camaras_desde_casa(filtro: set[str] | None = None) -> list[dict]:
    """Lista de cámaras activas con sus parámetros reales (acción propia de ws.php)."""
    try:
        r = subprocess.run(["php", os.path.join(PROYECTO, "ws.php"),
                            "listado_camaras_bench"],
                           capture_output=True, text=True, timeout=30, cwd=PROYECTO)
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        return []
    out = []
    for c in data:
        cam = str(c.get("cam"))
        if filtro and cam not in filtro:
            continue
        if not str(c.get("url_conexion", "")).lower().startswith("rtsp://"):
            continue
        out.append(c)
    return out


# --------------------------------------------------------------------------- sonda
class CameraProbe(threading.Thread):
    """Simula el ciclo movimiento→clip de UNA cámara y solo registra eventos."""

    def __init__(self, cam: dict, salida, hasta: float, fps_max: float = 12.0):
        super().__init__(daemon=True, name=f"probe-{cam['cam']}")
        from motor.core.motion import MotionConfig, MotionDetector

        self.cam = cam
        self.cam_id = str(cam["cam"])
        self.salida = salida
        self.hasta = hasta
        fps = float(cam.get("fps") or 12)
        sens = max(1, int(cam.get("sensibilidad") or 1))
        self.sleep_s = 1.0 / max(1.0, min(fps, fps_max))
        self.skip = sens
        cfg = MotionConfig(
            segundos_analizar=int(cam.get("segundos_analizar") or 2),
            porcentaje_mov=int(cam.get("porcentaje_mov") or 35),
            dontCare=int(cam.get("dontCare") or 120),
            fps=int(fps),
            sensibilidad=sens,
            threshold=int(cam.get("threshold") or 15),
            blur=int(cam.get("blur") or 15),
            dilate=int(cam.get("dilate") or 2),
            dontCare_total=int(cam.get("dontCare") or 120) * 2,
        )
        self.detector = MotionDetector(cfg)
        self.resize = max(1, int(cam.get("redimesionframe") or 100)) / 100.0
        self.seg_antes = float(cam.get("seg_antes") or 2.0)
        self.seg_despues = float(cam.get("seg_despues") or 2.0)
        self.max_clip_s = float(cam.get("maximo_videos") or 60)
        self.frames = 0
        self.clips = 0
        self.video_s = 0.0
        self.t0 = time.time()

    def _log(self, **kw):
        kw.update({"t": datetime.now().isoformat(timespec="seconds"), "cam": self.cam_id})
        self.salida(kw)

    def run(self) -> None:
        import cv2

        # No se toca OPENCV_FFMPEG_CAPTURE_OPTIONS global: contaminaría otros procesos del
        # motor en la misma máquina (y los tests). El buffer bajo se pide por captura.
        grabando = False
        clip_start = 0.0
        sin_mov_desde = None
        ultimo_status = time.time()

        while not _stop.is_set() and time.time() < self.hasta:
            cap = cv2.VideoCapture(self.cam["url_conexion"])
            if not cap.isOpened():
                self._log(evento="error", detalle="no se pudo abrir el stream")
                time.sleep(5)
                continue
            fallos = 0
            i = 0
            while not _stop.is_set() and time.time() < self.hasta:
                time.sleep(self.sleep_s)
                ok, frame = cap.read()
                if not ok or frame is None:
                    fallos += 1
                    if fallos > 20:
                        self._log(evento="reconexion", fallos=fallos)
                        break
                    continue
                fallos = 0
                i += 1
                if i % self.skip:
                    continue
                if self.resize != 1.0:
                    frame = cv2.resize(frame, None, fx=self.resize, fy=self.resize,
                                       interpolation=cv2.INTER_AREA)
                _motion, hay = self.detector.process(frame)
                self.frames += 1
                ahora = time.time()

                if hay and not grabando:
                    grabando = True
                    clip_start = ahora
                    self._log(evento="motion_start")
                elif hay:
                    sin_mov_desde = None
                elif grabando:
                    sin_mov_desde = sin_mov_desde or ahora
                    if (ahora - sin_mov_desde) >= self.seg_despues or \
                            (ahora - clip_start) >= self.max_clip_s:
                        dur = ahora - clip_start
                        self.clips += 1
                        self.video_s += dur
                        self._log(evento="motion_end", dur_s=round(dur, 1),
                                  frames=i)
                        grabando = False
                        sin_mov_desde = None

                if ahora - ultimo_status >= 30:
                    ultimo_status = ahora
                    self._log(evento="status", frames=self.frames,
                              fps_lectura=round(self.frames / max(1e-9, ahora - self.t0), 1),
                              clips=self.clips, segundos_video=round(self.video_s, 1))
            cap.release()
        if grabando:
            dur = time.time() - clip_start
            self.clips += 1
            self.video_s += dur
            self._log(evento="motion_end", dur_s=round(dur, 1), frames=self.frames,
                      cierre="fin_de_sonda")
        self._log(evento="fin", frames=self.frames, clips=self.clips,
                  segundos_video=round(self.video_s, 1))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--camaras", default=None, help="ids separados por coma")
    ap.add_argument("--minutes", type=float, default=60.0)
    ap.add_argument("--until", default=None, help="hora local HH:MM de parada (p. ej. 19:00)")
    ap.add_argument("--out", default=os.path.join(PROYECTO, "motor/sandbox_stream/live/probe.jsonl"))
    ap.add_argument("--fps-max", type=float, default=12.0)
    ap.add_argument("--nice", type=int, default=10)
    ap.add_argument("--cpus", default=None, help="afinidad, p. ej. 5-9")
    args = ap.parse_args()

    if args.nice:
        try:
            os.nice(args.nice)
        except OSError:
            pass
    if args.cpus:
        try:
            a, _, b = args.cpus.partition("-")
            cpus = set(range(int(a), int(b or a) + 1))
            os.sched_setaffinity(0, cpus)
        except (OSError, ValueError):
            pass

    filtro = {c.strip() for c in args.camaras.split(",")} if args.camaras else None
    camaras = camaras_desde_casa(filtro)
    if not camaras:
        print("sin cámaras disponibles (¿ws.php/BD?)", file=sys.stderr)
        return 2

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
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.flush()

    def _sig(*_a):
        _stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    probes = [CameraProbe(c, salida, hasta, fps_max=args.fps_max) for c in camaras]
    print(f"sonda: {len(probes)} cámaras, hasta {datetime.fromtimestamp(hasta):%H:%M:%S}, "
          f"salida {args.out}", flush=True)
    for p in probes:
        p.start()
    while any(p.is_alive() for p in probes) and not _stop.is_set():
        time.sleep(2)
    _stop.set()
    for p in probes:
        p.join(timeout=10)

    total_frames = sum(p.frames for p in probes)
    total_clips = sum(p.clips for p in probes)
    total_video = sum(p.video_s for p in probes)
    resumen = {
        "evento": "resumen", "t": datetime.now().isoformat(timespec="seconds"),
        "camaras": len(probes), "frames": total_frames, "clips": total_clips,
        "segundos_video": round(total_video, 1),
        "por_camara": {p.cam_id: {"frames": p.frames, "clips": p.clips,
                                 "segundos_video": round(p.video_s, 1)} for p in probes},
    }
    salida(resumen)
    fh.close()
    print(json.dumps(resumen, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
