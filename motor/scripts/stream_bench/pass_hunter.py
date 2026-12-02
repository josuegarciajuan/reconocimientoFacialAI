#!/usr/bin/env python3
"""Cazador de pasos reales — motor/scripts/stream_bench/pass_hunter.py

Captura clips CORTOS de personas reales a partir del movimiento de las cámaras, sin grabar
de forma continua. Por cada cámara:

- lee el RTSP a baja resolución y baja cadencia solo para el detector de movimiento
  (parámetros REALES de la BD, los mismos de `guarda_movimientosV3.py`);
- cuando arranca un movimiento, lanza UN `ffmpeg -c copy` de `--clip-s` segundos (sin
  recodificar, sin CPU de x264) y lo guarda en el banco;
- no captura si la cámara ya tiene un clip en vuelo (cooldown), ni si se alcanzaron los
  topes (`--max-por-camara`, `--max-gb`, disco libre mínimo);
- para sola a `--until HH:MM` o `--minutes`.

Salida: `motor/sandbox_stream/pasos/<cam>/<cam>_<hora>.mp4` + `pasos.jsonl` con un evento
por clip (inicio, duración, bytes, motivo de descarte).

Uso:
    motor/venv/bin/python -m motor.scripts.stream_bench.pass_hunter \
        --camaras 15,16,18,21 --until 11:00 --clip-s 20 --max-por-camara 30 \
        --out-dir /root/reconocimientoFacial/motor/sandbox_stream/pasos --nice 8 --cpus 5-9
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
_stop = threading.Event()


def camaras_desde_casa(filtro: set[str] | None = None) -> list[dict]:
    try:
        r = subprocess.run(["php", os.path.join(PROYECTO, "ws.php"), "listado_camaras_bench"],
                           capture_output=True, text=True, timeout=30, cwd=PROYECTO)
        data = json.loads(r.stdout.strip() or "[]")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        return []
    return [c for c in data
            if (not filtro or str(c.get("cam")) in filtro)
            and str(c.get("url_conexion", "")).lower().startswith("rtsp://")]


def disco_libre_gb(path: str) -> float:
    """Espacio libre del sistema de ficheros que contiene `path`.

    Sube por los padres hasta encontrar uno existente: se llama antes de crear el
    directorio de la cámara y si no, `disk_usage` lanzaría y devolveríamos 0 GB
    (bloquearía todas las capturas por "disco_bajo").
    """
    p = os.path.abspath(path)
    while True:
        if os.path.exists(p):
            try:
                return shutil.disk_usage(p).free / 1e9
            except OSError:
                return 0.0
        padre = os.path.dirname(p)
        if padre == p:
            return 0.0
        p = padre


class CameraHunter(threading.Thread):
    """Detecta movimiento en una cámara y lanza capturas cortas de personas."""

    def __init__(self, cam: dict, out_dir: str, salida, hasta: float, clip_s: float = 20.0,
                 cooldown_s: float = 12.0, max_clips: int = 30, min_free_gb: float = 15.0,
                 max_total_bytes: int = 0, fps_max: float = 8.0):
        super().__init__(daemon=True, name=f"hunter-{cam['cam']}")
        from motor.core.motion import MotionConfig, MotionDetector

        self.cam = cam
        self.cam_id = str(cam["cam"])
        self.base_dir = out_dir
        self.out_dir = os.path.join(out_dir, self.cam_id)
        self.salida = salida
        self.hasta = hasta
        self.clip_s = float(clip_s)
        self.cooldown_s = float(cooldown_s)
        self.max_clips = int(max_clips)
        self.min_free_gb = float(min_free_gb)
        self.max_total_bytes = int(max_total_bytes)
        self.fps_max = float(fps_max)

        fps = float(cam.get("fps") or 12)
        sens = max(1, int(cam.get("sensibilidad") or 1))
        self.every = max(1, int(round(fps / self.fps_max)) * sens)
        self.sleep_s = 1.0 / max(1.0, self.fps_max)
        self.resize = max(1, int(cam.get("redimesionframe") or 100)) / 100.0
        self.motion = MotionDetector(MotionConfig(
            segundos_analizar=int(cam.get("segundos_analizar") or 2),
            porcentaje_mov=int(cam.get("porcentaje_mov") or 35),
            dontCare=int(cam.get("dontCare") or 120),
            fps=int(fps), sensibilidad=sens,
            threshold=int(cam.get("threshold") or 15),
            blur=int(cam.get("blur") or 15),
            dilate=int(cam.get("dilate") or 2),
            dontCare_total=int(cam.get("dontCare") or 120) * 2,
        ))
        self.frames = 0
        self.clips = 0
        self.bytes = 0
        self.en_vuelo: subprocess.Popen | None = None
        self.en_vuelo_path = ""
        self.ultimo_fin = 0.0
        self.t0 = time.time()

    def _log(self, **kw):
        kw.update({"t": datetime.now().isoformat(timespec="seconds"), "cam": self.cam_id})
        self.salida(kw)

    def _puede_capturar(self) -> str:
        """Devuelve "" si puede capturar; si no, el motivo del bloqueo."""
        if self.clips >= self.max_clips:
            return "tope_clips"
        if self.en_vuelo is not None and self.en_vuelo.poll() is None:
            return "captura_en_curso"
        if (time.time() - self.ultimo_fin) < self.cooldown_s:
            return "cooldown"
        if disco_libre_gb(self.base_dir) < self.min_free_gb:
            return "disco_bajo"
        if self.max_total_bytes and self.bytes >= self.max_total_bytes:
            return "tope_bytes"
        return ""

    def _lanzar(self) -> None:
        os.makedirs(self.out_dir, exist_ok=True)
        nombre = f"{self.cam_id}_{datetime.now():%Y%m%d_%H%M%S}.mp4"
        destino = os.path.join(self.out_dir, nombre)
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-rtsp_transport", "tcp", "-fflags", "+genpts", "-i",
               self.cam["url_conexion"], "-t", str(self.clip_s), "-an",
               "-c:v", "copy", "-tag:v", "hvc1", "-movflags", "+faststart", destino]
        try:
            self.en_vuelo = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
            self.en_vuelo_path = destino
            self.clips += 1
            self._log(ev="captura", path=nombre, clip_s=self.clip_s)
        except OSError as exc:
            self.en_vuelo = None
            self._log(ev="error", detalle=f"ffmpeg no arranca: {exc}")

    def _cerrar_en_vuelo(self) -> None:
        if self.en_vuelo is None:
            return
        rc = self.en_vuelo.poll()
        if rc is None:
            return
        size = 0
        try:
            size = os.path.getsize(self.en_vuelo_path)
        except OSError:
            pass
        if rc != 0 or size < 100_000:
            try:
                os.remove(self.en_vuelo_path)
            except OSError:
                pass
            self.clips -= 1          # no cuenta como válido
            self._log(ev="descartado", path=os.path.basename(self.en_vuelo_path),
                      rc=rc, bytes=size)
        else:
            self.bytes += size
            self._log(ev="guardado", path=os.path.basename(self.en_vuelo_path),
                      bytes=size, total_clips=self.clips)
        self.en_vuelo = None
        self.en_vuelo_path = ""
        self.ultimo_fin = time.time()

    def run(self) -> None:
        import cv2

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
            i = 0
            ultimo_bloqueo = 0.0
            while not _stop.is_set() and time.time() < self.hasta:
                self._cerrar_en_vuelo()
                time.sleep(self.sleep_s)
                ok, frame = cap.read()
                if not ok or frame is None:
                    fallos += 1
                    if fallos > 20:
                        self._log(ev="reconexion", fallos=fallos)
                        break
                    continue
                fallos = 0
                i += 1
                if i % self.every:
                    continue
                if self.resize != 1.0:
                    frame = cv2.resize(frame, None, fx=self.resize, fy=self.resize,
                                       interpolation=cv2.INTER_AREA)
                _m, hay = self.motion.process(frame)
                self.frames += 1

                if hay:
                    motivo = self._puede_capturar()
                    if not motivo:
                        self._lanzar()
                    elif motivo not in ("captura_en_curso", "cooldown") and \
                            (time.time() - ultimo_bloqueo) >= 30:
                        # topes alcanzados: se registra cada 30 s para no inundar el log
                        ultimo_bloqueo = time.time()
                        self._log(ev="bloqueado", motivo=motivo)

                if time.time() - ultimo_status >= 60:
                    ultimo_status = time.time()
                    self._log(ev="status", frames=self.frames, clips=self.clips,
                              bytes=self.bytes,
                              disco_libre_gb=round(disco_libre_gb(self.base_dir), 1))
            cap.release()
        self._cerrar_en_vuelo()
        self._log(ev="fin", frames=self.frames, clips=self.clips, bytes=self.bytes)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--camaras", default=None)
    ap.add_argument("--minutes", type=float, default=120.0)
    ap.add_argument("--until", default=None)
    ap.add_argument("--out-dir", default=os.path.join(PROYECTO, "motor/sandbox_stream/pasos"))
    ap.add_argument("--clip-s", type=float, default=20.0)
    ap.add_argument("--cooldown-s", type=float, default=12.0)
    ap.add_argument("--max-por-camara", type=int, default=30)
    ap.add_argument("--max-gb", type=float, default=1.5)
    ap.add_argument("--min-free-gb", type=float, default=15.0)
    ap.add_argument("--fps-max", type=float, default=8.0)
    ap.add_argument("--nice", type=int, default=8)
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

    hasta = time.time() + args.minutes * 60
    if args.until:
        hh, _, mm = args.until.partition(":")
        objetivo = datetime.now().replace(hour=int(hh), minute=int(mm or 0), second=0,
                                          microsecond=0)
        if objetivo.timestamp() < time.time():
            objetivo = objetivo.replace(day=datetime.now().day)  # ya pasó: no esperar
        hasta = min(hasta, objetivo.timestamp())

    os.makedirs(args.out_dir, exist_ok=True)
    log_path = os.path.join(args.out_dir, "pasos.jsonl")
    fh = open(log_path, "a", encoding="utf-8")
    lock = threading.Lock()

    def salida(ev: dict) -> None:
        with lock:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            fh.flush()

    def _sig(*_a):
        _stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    max_total_bytes = int(args.max_gb * 1e9 / max(1, len(camaras)))
    hilos = [CameraHunter(c, args.out_dir, salida, hasta, clip_s=args.clip_s,
                          cooldown_s=args.cooldown_s, max_clips=args.max_por_camara,
                          min_free_gb=args.min_free_gb,
                          max_total_bytes=max_total_bytes, fps_max=args.fps_max)
             for c in camaras]
    print(f"cazador: {len(hilos)} cámaras, clip {args.clip_s}s, hasta "
          f"{datetime.fromtimestamp(hasta):%H:%M:%S}, salida {args.out_dir}", flush=True)
    for h in hilos:
        h.start()
    while any(h.is_alive() for h in hilos) and not _stop.is_set():
        time.sleep(5)
    _stop.set()
    for h in hilos:
        h.join(timeout=90)
    resumen = {"ev": "resumen", "t": datetime.now().isoformat(timespec="seconds"),
               "camaras": len(hilos),
               "clips": sum(h.clips for h in hilos),
               "bytes": sum(h.bytes for h in hilos),
               "por_camara": {h.cam_id: {"clips": h.clips, "bytes": h.bytes}
                              for h in hilos}}
    salida(resumen)
    fh.close()
    print(json.dumps(resumen, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
