#!/usr/bin/env python3
"""Banco del PROVEEDOR REAL (MediaPipe Pose Landmarker) en servidor (COR-07).

Ejecutar con el venv propio de JosVision (mediapipe instalado). Mide con el
modelo autorizado sobre una fuente MJPEG controlada (escena artificial sin
persona: mide capacidad de inferencia, NO precision de seguimiento humano):

* 1..N camaras, cada una con su propia fuente MJPEG (contenido diferenciado),
  sesiones reales del motor (planificador + asociacion + publicacion JVR1).
* FPS de entrada, FPS de percepcion valida (resultados publicados), latencia
  interna p50/p95/p99, tiempo de inferencia, memoria RSS.
* Reconciliacion de contadores.

Uso:
  LD_LIBRARY_PATH=... /root/.venvs/josvision-runtime/bin/python \
      labs/josvision/tools/rt_real_model_bench.py \
      [--cameras 1] [--seconds 15] [--resolution 320x240] [--out json]
"""
from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import platform
import sys
import threading
import time

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)
MODEL = os.path.join(LAB, "src", "josvision_lab", "labui-assets", "pose_landmarker_lite.task")


def _frame(seq: int, w: int, h: int, color_shift: int) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), (16 + color_shift, 22, 32))
    d = ImageDraw.Draw(img)
    for i in range(8):
        on = (seq >> i) & 1
        x0 = 6 + i * max(6, w // 30)
        d.rectangle([x0, 6, x0 + max(3, w // 40), 6 + (14 if on else 5)],
                    fill=(56, 189, 248) if on else (50, 60, 80))
    x = (seq * 5 + color_shift * 13) % max(1, w - 20)
    d.rectangle([x, h // 2, x + 12, h // 2 + 18], fill=(245, 158, 11))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class MjpegCam:
    def __init__(self, w, h, fps, shift):
        self.w, self.h, self.fps, self.shift = w, h, fps, shift
        self._stop = threading.Event()
        ref = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                i = 0
                try:
                    while not ref._stop.is_set():
                        i += 1
                        body = _frame(i, ref.w, ref.h, ref.shift)
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(body)).encode() + b"\r\n\r\n" + body + b"\r\n")
                        self.wfile.flush()
                        time.sleep(1.0 / ref.fps)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                self.close_connection = True

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/stream"

    def stop(self):
        self._stop.set()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:  # noqa: BLE001
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cameras", type=int, default=1)
    ap.add_argument("--seconds", type=float, default=15.0)
    ap.add_argument("--resolution", default="320x240")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--out", default="")
    ap.add_argument("--profile", default="GENERAL_REALTIME")
    args = ap.parse_args(argv)
    w, h = (int(x) for x in args.resolution.lower().split("x"))

    from josvision_runtime import (
        EngineConfig, RealtimeEngine, TransportServer, get_profile, open_source,
    )
    from josvision_runtime.inference import MediaPipePoseProvider
    from josvision_runtime.sources import LocalClock

    probe = MediaPipePoseProvider(model_path=args.model)
    info = probe.info().as_dict()
    probe.close()
    if not info.get("available"):
        print(json.dumps({"ok": False, "blocked": True,
                          "reason": info.get("unavailable_reason")}, ensure_ascii=False))
        return 3

    cams = [MjpegCam(w, h, args.fps, shift=i * 20) for i in range(args.cameras)]
    transport = TransportServer(secret="").start()
    engines = []
    try:
        t0 = time.time()
        for i, cam in enumerate(cams):
            clock = LocalClock()
            src = open_source("mjpeg_http", scope="lab", camera_id=f"cam{i}", session_id=f"b{i}",
                              url=cam.url, clock=clock)
            prov = MediaPipePoseProvider(model_path=args.model)
            prov.warmup()
            eng = RealtimeEngine(src, prov, config=EngineConfig(
                scope="lab", session_id=f"b{i}", profile=args.profile, workers=1,
                channel=f"lab:cam{i}:b{i}"), transport=transport, clock=clock)
            eng.start()
            engines.append(eng)
        time.sleep(args.seconds)
        rows = []
        for i, eng in enumerate(engines):
            st = eng.status()
            proc = st["processing"]
            lat = st["latency"]["internal"]
            rec = eng.counters.reconcile(
                selected_pending=proc["scheduler"]["pending_total"],
                inference_inflight=proc["scheduler"]["inflight_total"])
            rows.append({
                "camera": i,
                "input_fps": proc.get("input_fps"),
                "perception_fps": proc.get("perception_fps"),
                "inference_p50_ms": proc.get("inference_p50_ms"),
                "inference_p95_ms": proc.get("inference_p95_ms"),
                "internal_p50_ms": lat.get("p50"),
                "internal_p95_ms": lat.get("p95"),
                "internal_p99_ms": lat.get("p99"),
                "latency_samples": lat.get("n"),
                "counters": proc.get("counters"),
                "reconcile_ok": rec["ok"],
                "verdict_satisfied": st["verdict"]["satisfied"],
                "verdict_reasons": st["verdict"]["reasons"][:6],
                "diagnostics": st["diagnostics"]["confirmed"],
                "rss_mb": (st.get("resources") or {}).get("memory_rss_mb"),
                "provider": (proc.get("provider") or {}).get("name"),
                "provider_is_real": bool((proc.get("provider") or {}).get("is_real")),
                "model_hash": (proc.get("provider") or {}).get("model_hash"),
                "pose_status_sample": ((st.get("synchronization") or {}).get("current") or {}).get(
                    "quality"),
            })
        profile = get_profile(args.profile)
        out = {
            "schema": "josvision.rt-real-model-bench/1",
            "ok": True,
            "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": platform.node(), "platform": platform.platform(),
            "cameras": args.cameras, "seconds_requested": args.seconds,
            "seconds_effective": round(time.time() - t0, 2),
            "resolution": [w, h], "source_fps": args.fps,
            "provider": {"name": "mediapipe-pose-server", "is_real": True,
                         "model": "pose_landmarker_lite", "model_hash": info.get("model_hash"),
                         "hardware": info.get("hardware")},
            "profile": {"id": profile["id"], "version": profile["version"],
                        "min_fps": profile["perception_fps_min"],
                        "max_p95_ms": profile["max_p95_ms"]},
            "human_subject_present": False,
            "note": ("escena artificial sin persona: mide CAPACIDAD de inferencia real; "
                     "no certifica seguimiento humano ni latencia fisica"),
            "per_camera": rows,
        }
        if args.out:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(out, fh, ensure_ascii=False, indent=2, sort_keys=True)
        print(json.dumps({"ok": True, "cameras": args.cameras,
                          "per_camera": [{k: r[k] for k in (
                              "camera", "input_fps", "perception_fps", "internal_p50_ms",
                              "internal_p95_ms", "inference_p50_ms", "verdict_satisfied",
                              "reconcile_ok")} for r in rows]}, ensure_ascii=False))
        return 0
    finally:
        for eng in engines:
            try:
                eng.close()
            except Exception:  # noqa: BLE001
                pass
        transport.stop()
        for cam in cams:
            cam.stop()


if __name__ == "__main__":
    sys.exit(main())
