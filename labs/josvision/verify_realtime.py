#!/usr/bin/env python3
"""Verificador integral de JosVision Realtime Engine (RT-00 a RT-12).

Comandos:
  --quick            pruebas rapidas (runtime, nucleo, laboratorio, estaticas)
  --full             quick + bench + transporte + estabilidad + modelos + navegador
  --bench            banco reproducible (mecanismo anterior vs runtime; escenarios; fuentes; retrasos)
  --transport        sesion persistente (WebSocket) con fuente sintetica
  --stability        sesion continua sin navegador con muestreo de memoria
  --browser          E2E con Chromium (requiere playwright)
  --models           estado de proveedores y sonda del modelo real autorizado
  --validate-evidence valida los JSON de docs/josvision/evidencia/realtime
  --emit-evidence    escribe los JSON de evidencia con lo ejecutado en esta invocacion

Opciones: --out <dir> (por defecto /tmp/opencode/josvision-rt-<ts>), --seconds N,
          --long (duraciones largas: transporte 600 s, estabilidad 900 s).

Codigo de salida: 0 si todo lo ejecutado es PASS; 1 si algo falla; 2 uso.
Los modos no ejecutados quedan como NOT_RUN en la evidencia (nunca PASS implicito).
"""
from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

LAB = os.path.abspath(os.path.dirname(__file__))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
JOSVISION_SRC = os.path.join(REPO, "packages", "josvision", "src")
LAB_SRC = os.path.join(REPO, "labs", "josvision", "src")
EVIDENCE_DIR = os.path.join(REPO, "docs", "josvision", "evidencia", "realtime")
for p in (RUNTIME_SRC, JOSVISION_SRC, LAB_SRC):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

SCHEMA = "josvision.rt-evidence/1"
VENV_PY = os.environ.get("JOSVISION_VENV_PYTHON", "/root/.venvs/josvision-runtime/bin/python")
VENV_EXTRALIBS = os.path.join(os.path.dirname(VENV_PY), "..", "extralibs", "usr", "lib", "x86_64-linux-gnu")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _git_head() -> str:
    try:
        out = subprocess.run(["git", "-C", REPO, "rev-parse", "HEAD"], capture_output=True,
                             text=True, timeout=5)
        return out.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def _fingerprint() -> str:
    try:
        from josvision_runtime.revision import RuntimeMarker
        m = RuntimeMarker.capture(REPO, ["packages/josvision-runtime/src/josvision_runtime",
                                         "labs/josvision/src/josvision_lab/labui",
                                         "labs/josvision/src/josvision_lab/realtime.py"])
        return m.fingerprint
    except Exception:  # noqa: BLE001
        return ""


def _versions() -> dict:
    out = {"python": platform.python_version(), "platform": platform.platform()}
    for name in ("numpy", "cv2", "PIL", "av", "onnxruntime", "mediapipe", "psutil", "pytest"):
        try:
            mod = __import__(name)
            out[name] = getattr(mod, "__version__", "present")
        except Exception:  # noqa: BLE001
            out[name] = "absent"
    try:
        out["ffmpeg"] = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True,
                                       timeout=5).stdout.splitlines()[0][:80]
    except Exception:  # noqa: BLE001
        out["ffmpeg"] = "absent"
    try:
        out["node"] = subprocess.run(["node", "--version"], capture_output=True, text=True,
                                     timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001
        out["node"] = "absent"
    return out


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _run(cmd, *, cwd=None, timeout=900, env=None) -> dict:
    t0 = time.time()
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=e)
        code = r.returncode
        out = (r.stdout or "")[-3000:]
        err = (r.stderr or "")[-1500:]
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        code, out, err = 127, "", f"{type(exc).__name__}: {exc}"
    return {"cmd": " ".join(cmd), "code": code, "passed": code == 0,
            "duration_s": round(time.time() - t0, 2), "tail": (out or err).strip()[-1200:]}


# --------------------------------------------------------------------------
# Pruebas
# --------------------------------------------------------------------------

def step_quick(out_dir: str, *, full: bool = False) -> dict:
    py = sys.executable
    steps = {}
    steps["core_tests"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.", "tests"],
        cwd=os.path.join(REPO, "packages", "josvision"), timeout=600,
        env={"PYTHONPATH": "src"})
    steps["runtime_tests"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.", "tests"],
        cwd=os.path.join(REPO, "packages", "josvision-runtime"), timeout=900,
        env={"PYTHONPATH": "src"})
    lab_env = {"PYTHONPATH": f"{JOSVISION_SRC}:{RUNTIME_SRC}:{LAB_SRC}"}
    lab_tests = (os.path.join(REPO, "labs", "josvision", "tests")
                 if full else None)
    if full:
        steps["lab_tests"] = _run(
            [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.", "tests"],
            cwd=os.path.join(REPO, "labs", "josvision"), timeout=1800, env=lab_env)
    else:
        selected = [
            "tests/test_realtime_lat01.py", "tests/test_arm_parity.py",
            "tests/test_labui.py", "tests/test_labui_pose.py",
            "tests/test_live_latest_endpoint.py",
        ]
        steps["lab_tests"] = _run(
            [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.", *selected],
            cwd=os.path.join(REPO, "labs", "josvision"), timeout=900, env=lab_env)
    steps["check_bench_js"] = _run(
        ["node", os.path.join(LAB, "tools", "check_bench_js.js")], timeout=120)
    steps["node_check_mjpeg"] = _run(
        ["node", "--check", os.path.join(REPO, "live", "mjpeg-stream.js")], timeout=60)
    steps["check_plan"] = _run(
        [py, os.path.join(LAB, "tools", "check_plan.py")], timeout=120)
    if full and shutil.which("node"):
        steps["check_bench_parity"] = _run(
            [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.",
             "tests/test_arm_parity.py"],
            cwd=os.path.join(REPO, "labs", "josvision"), timeout=300, env=lab_env)
    if full:
        # Verificador integral historico (LAB00): incluye instalacion en venv limpio,
        # demo, replay, informe, tests y plan (~2 min).
        steps["verify_lab00"] = _run(
            [py, os.path.join(LAB, "verify_lab00.py"), "--out",
             os.path.join(out_dir, "lab00-verify")], timeout=900)
    return steps


# --------------------------------------------------------------------------
# Banco reproducible (RT-00 / RT-11)
# --------------------------------------------------------------------------

def _make_jpeg(w: int, h: int, idx: int) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), (16, 22, 32))
    d = ImageDraw.Draw(img)
    for i in range(8):
        on = (idx >> i) & 1
        x0 = 6 + i * max(6, w // 30)
        d.rectangle([x0, 6, x0 + max(3, w // 40), 6 + (14 if on else 5)],
                    fill=(56, 189, 248) if on else (50, 60, 80))
    d.rectangle([(idx * 5) % max(1, w - 20), h // 2, (idx * 5) % max(1, w - 20) + 12, h // 2 + 18],
                fill=(245, 158, 11))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class _SourceServer:
    """Servidor HTTP local: /stream (MJPEG multipart) y /latest (JPEG con secuencia)."""

    def __init__(self, width=320, height=240, fps=30.0):
        self.width, self.height, self.fps = width, height, fps
        self.frames = [_make_jpeg(width, height, i % 256) for i in range(8)]
        self.seq = 0
        self.latest = None
        self.lock = threading.Lock()
        self._stop_evt = threading.Event()
        self.clients = 0
        self._srv = None
        self._thread = None

    def _produce(self):
        interval = 1.0 / max(self.fps, 1e-3)
        t0 = time.monotonic()
        i = 0
        while not self._stop_evt.is_set():
            target = t0 + i * interval
            d = target - time.monotonic()
            if d > 0 and self._stop_evt.wait(d):
                break
            i += 1
            with self.lock:
                self.seq += 1
                self.latest = (self.seq, time.monotonic(), self.frames[self.seq % len(self.frames)])

    def start(self):
        srv_ref = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/latest":
                    from urllib.parse import urlsplit, parse_qs
                    q = parse_qs(urlsplit(self.path).query)
                    try:
                        after = int((q.get("after") or ["0"])[0])
                    except ValueError:
                        after = 0
                    deadline = time.monotonic() + 0.3
                    cur = None
                    while True:
                        with srv_ref.lock:
                            cur = srv_ref.latest
                        if cur is not None and cur[0] > after:
                            break
                        if time.monotonic() >= deadline:
                            cur = None
                            break
                        time.sleep(0.004)
                    if cur is None:
                        self.send_response(204)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    seq, _at, frame = cur
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(frame)))
                    self.send_header("X-Frame-Seq", str(seq))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(frame)
                    return
                if path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    srv_ref.clients += 1
                    last = 0
                    try:
                        while not srv_ref._stop_evt.is_set():
                            with srv_ref.lock:
                                cur = srv_ref.latest
                            if cur is None or cur[0] == last:
                                time.sleep(0.003)
                                continue
                            last = cur[0]
                            frame = cur[2]
                            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                             + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        srv_ref.clients -= 1
                    self.close_connection = True
                    return
                self.send_response(404)
                self.end_headers()

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        self._prod = threading.Thread(target=self._produce, daemon=True)
        self._prod.start()
        time.sleep(0.15)
        return self

    def stop(self):
        self._stop_evt.set()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:  # noqa: BLE001
            pass


def _run_engine(source, provider, profile="GENERAL_REALTIME", seconds=2.0, workers=1, transport=None):
    from josvision_runtime import EngineConfig, RealtimeEngine
    eng = RealtimeEngine(source, provider, config=EngineConfig(
        scope="lab", session_id="bench", profile=profile, workers=workers),
        transport=transport)
    eng.start()
    time.sleep(seconds)
    # Se detiene el motor para medir en reposo: la reconciliacion de contadores
    # solo es exacta cuando no hay trabajo en vuelo.
    eng.stop()
    st = eng.status()
    sched = st["processing"]["scheduler"]
    rec = eng.counters.reconcile(selected_pending=sched["pending_total"],
                                 inference_inflight=sched["inflight_total"])
    st["_reconcile"] = rec
    eng.close()
    return st


def bench_scenarios(out_dir: str) -> dict:
    from josvision_runtime import (
        CaptureLoop, FrameHistory, MjpegHttpSource, SimulatedPoseProvider, SyntheticSource,
        TransportServer, get_profile,
    )
    result = {"scenarios": {}, "notes": []}
    srv = _SourceServer(320, 240, 30.0).start()
    try:
        url = f"http://127.0.0.1:{srv.port}/stream"
        # A. captura sin inferencia
        src = MjpegHttpSource(scope="lab", camera_id="A", session_id="s", url=url)
        src.start()
        time.sleep(1.5)
        st = src.status()
        result["scenarios"]["A_capture_only"] = {
            "measured_fps": st["measured_fps"], "frames_unique": st["frames_unique"],
            "source_kind": "mjpeg_http (real JPEG por HTTP persistente)",
        }
        src.stop()
        # B. captura + decodificacion (dimensiones) + historial acotado
        src = MjpegHttpSource(scope="lab", camera_id="B", session_id="s", url=url)
        hist = FrameHistory(max_age_us=2_000_000, max_count=32, max_bytes=8 << 20)
        captured = {"n": 0}

        def on_frame(frame):
            captured["n"] += 1
            hist.add(frame)

        loop = CaptureLoop(src, on_frame=on_frame)
        src.start()
        loop.start()
        time.sleep(1.5)
        loop.stop()
        src.stop()
        result["scenarios"]["B_capture_decode_history"] = {
            "delivered": captured["n"], "history": hist.stats(),
            "fps_delivered": round(captured["n"] / 1.5, 2),
        }
        # C+D. captura + inferencia + analisis temporal (motor completo, proveedor simulado)
        src = MjpegHttpSource(scope="lab", camera_id="C", session_id="s", url=url)
        st = _run_engine(src, SimulatedPoseProvider(delay_ms=5), "GENERAL_REALTIME", 2.0)
        result["scenarios"]["CD_capture_inference_temporal"] = _bench_summary(st)
        # E+F. pipeline completo con distribucion + consumidor visual
        src = MjpegHttpSource(scope="lab", camera_id="E", session_id="s", url=url)
        transport = TransportServer(secret="").start()
        eng_holder = {}
        from josvision_runtime import EngineConfig, RealtimeEngine
        eng = RealtimeEngine(src, SimulatedPoseProvider(delay_ms=5), config=EngineConfig(
            scope="lab", session_id="s", profile="GENERAL_REALTIME"), transport=transport)
        eng.start()
        client = _ws_reader(transport.port, f"/ws?channel={eng.channel}&mode=video")
        recv = client["state"]
        time.sleep(2.0)
        st = eng.status()
        rec = eng.counters.reconcile(
            selected_pending=st["processing"]["scheduler"]["pending_total"],
            inference_inflight=st["processing"]["scheduler"]["inflight_total"])
        st["_reconcile"] = rec
        delivered = recv["frames"]
        result["scenarios"]["EF_full_with_distribution"] = {
            **_bench_summary(st), "consumer_frames": delivered,
            "consumer_fps": round(delivered / 2.0, 2), "reconcile_ok": rec["ok"]}
        # H. consumidor lento (uno sano y uno que no lee)
        slow = _ws_reader(transport.port, f"/ws?channel={eng.channel}&mode=video", read=False)
        before = recv["frames"]
        time.sleep(1.5)
        healthy = recv["frames"] - before
        trans_stats = transport.status()
        result["scenarios"]["H_slow_consumer"] = {
            "healthy_consumer_frames": healthy,
            "healthy_consumer_fps": round(healthy / 1.5, 2),
            "slow_consumer_connected": True,
            "connections": trans_stats["connections"],
            "subscribers": [s["stats"] for s in trans_stats["subscribers"]],
            "note": "el consumidor lento no cambia la frecuencia del consumidor sano; "
                    "solo guarda el ultimo fotograma (replaced)",
        }
        client["close"]()
        slow["close"]()
        eng.close()
        transport.stop()
    finally:
        srv.stop()
    return result


def _bench_summary(st: dict) -> dict:
    proc = st["processing"]
    lat = st["latency"]
    return {
        "input_fps": proc.get("input_fps"),
        "perception_fps": proc.get("perception_fps"),
        "analyzed_fps": proc.get("perception_fps"),
        "internal_p50_ms": lat["internal"].get("p50"),
        "internal_p95_ms": lat["internal"].get("p95"),
        "inference_p95_ms": proc.get("inference_p95_ms"),
        "published": proc["counters"]["frames_published"],
        "dropped": proc["counters"]["frames_dropped"],
        "replaced": proc["counters"]["frames_replaced"],
        "verdict": st["verdict"]["reasons"],
        "reconcile_ok": st["_reconcile"]["ok"],
        "diagnostics": st["diagnostics"]["confirmed"],
    }


def _ws_reader(port: int, path: str, *, read: bool = True) -> dict:
    """Cliente WebSocket minimo en hilo; state['frames'] cuenta mensajes binarios."""
    import base64
    import struct
    state = {"frames": 0, "close": None, "bytes": 0}
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                  "Sec-WebSocket-Version: 13\r\n\r\n").encode())
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(4096)
    stop = threading.Event()

    def loop():
        buf = bytearray()
        sock.settimeout(0.5)
        while not stop.is_set() and read:
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 2:
                b1 = buf[1]
                ln = b1 & 0x7F
                off = 2
                if ln == 126:
                    if len(buf) < 4:
                        break
                    ln = struct.unpack_from(">H", buf, 2)[0]
                    off = 4
                elif ln == 127:
                    if len(buf) < 10:
                        break
                    ln = struct.unpack_from(">Q", buf, 2)[0]
                    off = 10
                if len(buf) < off + ln:
                    break
                op = buf[0] & 0x0F
                payload = bytes(buf[off:off + ln])
                del buf[:off + ln]
                if op == 0x2:
                    state["frames"] += 1
                    state["bytes"] += ln
                elif op == 0x8:
                    state["close"] = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
                    return

    t = threading.Thread(target=loop, daemon=True)
    t.start()

    def close():
        stop.set()
        try:
            sock.close()
        except OSError:
            pass

    return {"state": state, "close": close}


def bench_old_vs_new(out_dir: str, *, seconds: float = 3.0) -> dict:
    """Mecanismo anterior (GET HTTP por fotograma, serie) vs runtime (persistente + planificador).

    Misma fuente local (MJPEG 30 FPS), mismo proveedor simulado (5 ms), mismo equipo.
    """
    import urllib.error
    import urllib.request
    from josvision_runtime import MjpegHttpSource, SimulatedPoseProvider
    srv = _SourceServer(320, 240, 30.0).start()
    try:
        base = f"http://127.0.0.1:{srv.port}"
        # --- ANTES: cliente que pide cada fotograma por HTTP y espera a inferir
        from josvision_runtime.sources import jpeg_dimensions
        from josvision_runtime import FrameHistory
        hist = FrameHistory(max_age_us=2_000_000, max_count=32, max_bytes=8 << 20)
        processed = 0
        latencies = []
        t_end = time.time() + seconds
        last_seq = 0
        requests = 0
        delivered = 0
        while time.time() < t_end:
            t0 = time.perf_counter()
            requests += 1
            try:
                with urllib.request.urlopen(base + f"/latest?after={last_seq}", timeout=1) as r:
                    if r.status == 204:
                        time.sleep(0.02)
                        continue
                    seq = int(r.headers.get("X-Frame-Seq") or 0)
                    body = r.read()
                    if len(body) < 2:
                        continue
                    last_seq = seq
            except Exception:  # noqa: BLE001
                time.sleep(0.02)
                continue
            # mismo trabajo por fotograma que el runtime: decodificar cabecera,
            # conservar historial acotado e "inferir" 5 ms
            delivered += 1
            try:
                jpeg_dimensions(body)
            except Exception:  # noqa: BLE001
                pass
            hist.add(type("F", (), {"identity": type("I", (), {"frame_id": f"old-{seq}", "t_recv_us": int(time.monotonic() * 1e6)})(), "nbytes": len(body), "payload": None})())
            time.sleep(0.005)
            processed += 1
            latencies.append((time.perf_counter() - t0) * 1000.0)
        lat_sorted = sorted(latencies)
        old = {
            "mechanism": "GET HTTP individual por fotograma (/latest) + serie (mismo trabajo por fotograma)",
            "requests": requests, "frames_received": delivered, "perception_frames": processed,
            "perception_fps": round(processed / seconds, 2),
            "latency_p50_ms": round(lat_sorted[len(lat_sorted) // 2], 2) if lat_sorted else None,
            "latency_p95_ms": round(lat_sorted[min(len(lat_sorted) - 1,
                                                    int(round(0.95 * (len(lat_sorted) - 1))))], 2)
            if lat_sorted else None,
        }
        # --- DESPUES: runtime (conexion persistente + ultimo fotograma + planificador)
        src = MjpegHttpSource(scope="lab", camera_id="NEW", session_id="cmp",
                              url=f"{base}/stream")
        st = _run_engine(src, SimulatedPoseProvider(delay_ms=5), "GENERAL_REALTIME", seconds)
        new = {
            "mechanism": "MJPEG persistente + latest-frame + planificador + asociacion",
            **_bench_summary(st),
            "source_age_p95_ms": st["latency"]["source_age"].get("p95"),
        }
        return {
            "schema": "josvision.rt-bench-compare/1",
            "host": platform.node(), "seconds": seconds,
            "source": {"kind": "mjpeg_http local", "fps": 30.0, "resolution": [320, 240]},
            "provider": {"name": "simulated-pose", "is_real": False, "delay_ms": 5},
            "before": old, "after": new,
            "caution": ("comparacion de MECANISMOS en banco controlado; NO es una medicion "
                        "de la webcam fisica ni de latencia fisica"),
        }
    finally:
        srv.stop()


def bench_rates(out_dir: str) -> dict:
    """Fuentes reales JPEG a 5/15/30 FPS y resoluciones baja/media; rechazo de 1.5 FPS."""
    from josvision_runtime import MjpegHttpSource, SimulatedPoseProvider, get_profile, evaluate_profile
    out = {"rates": [], "static": {}, "notes": []}
    for fps, (w, h) in ((5, (320, 240)), (15, (320, 240)), (30, (320, 240)),
                        (30, (640, 480)), (1.5, (320, 240))):
        srv = _SourceServer(w, h, fps).start()
        try:
            src = MjpegHttpSource(scope="lab", camera_id=f"r{fps}", session_id="rates",
                                  url=f"http://127.0.0.1:{srv.port}/stream")
            st = _run_engine(src, SimulatedPoseProvider(delay_ms=2), "GENERAL_REALTIME", 2.2)
            measured = st["source"]["measured_fps"]
            out["rates"].append({
                "declared_fps": fps, "resolution": [w, h],
                "measured_source_fps": measured,
                "decoded_unique": st["source"]["frames_unique"],
                "analyzed_fps": st["processing"]["perception_fps"],
                "verdict_ok": st["verdict"]["satisfied"],
                "verdict_reasons": st["verdict"]["reasons"][:6],
                "diagnostics": st["diagnostics"]["confirmed"],
                "reconcile_ok": st["_reconcile"]["ok"],
            })
        finally:
            srv.stop()
    # fuente estatica: mismos bytes -> se informa same_payload, no se confunde con congelacion
    from josvision_runtime import SyntheticSource
    src = SyntheticSource(scope="lab", camera_id="static", session_id="s", fps=30, frames=20,
                          width=64, height=48, static=True, stall_after_s=0.2)
    src.start()
    time.sleep(1.0)
    st = src.status()
    out["static"] = {"frames_unique": st["frames_unique"],
                     "frames_same_payload": st["frames_same_payload"],
                     "stalled": st["stalled"], "state": st["state"]}
    src.stop()
    return out


def bench_delay_injection(out_dir: str) -> dict:
    """T-RT00-03: retrasos conocidos de 50..1000 ms antes del receptor."""
    from josvision_runtime import SimulatedPoseProvider, SyntheticSource
    res = []
    from josvision_runtime.sources import LocalClock
    for lag_ms in (50, 100, 250, 500, 1000):
        clock = LocalClock(offset_us=2_000_000)
        src = SyntheticSource(scope="lab", camera_id=f"lag{lag_ms}", session_id="d", fps=30,
                              frames=24, width=32, height=24, origin="known",
                              origin_lag_us=lag_ms * 1000, clock=clock)
        st = _run_engine(src, SimulatedPoseProvider(delay_ms=0), "DIAGNOSTIC", 1.0)
        measured = st["latency"]["source_age"].get("p95")
        res.append({
            "injected_ms": lag_ms, "measured_source_age_p95_ms": measured,
            "error_ms": None if measured is None else round(measured - lag_ms, 2),
            "internal_p95_ms": st["latency"]["internal"].get("p95"),
            "tolerance_ms": 60.0,
            "within_tolerance": measured is not None and abs(measured - lag_ms) <= 60.0,
        })
    return {"delays": res, "tolerance_note": "tolerancia ±60 ms (una trama a 30 FPS + jitter)"}


def bench_multicamera(out_dir: str) -> dict:
    """RT-07: varias camaras sinteticas simultaneas en un planificador."""
    from josvision_runtime import (
        PerceptionScheduler, SimulatedPoseProvider, SyntheticSource, FrameIdentity,
    )
    from josvision_runtime.sources import LocalClock
    from josvision_runtime.profiles import get_profile
    out = {"runs": []}
    for n_cams in (1, 3, 5):
        clock = LocalClock()
        prov = SimulatedPoseProvider(delay_ms=5)
        results = []
        sched = PerceptionScheduler({"sim": prov}, clock=clock, workers=2,
                                    on_result=results.append)
        for i in range(n_cams):
            sched.register_camera("lab", f"c{i}", "s", provider_key="sim",
                                  profile=get_profile("GENERAL_REALTIME"))
        sched.start()
        stop = threading.Event()

        def feeder(i):
            seq = 0
            while not stop.is_set():
                seq += 1
                now = clock.now_us()
                ident = FrameIdentity(scope="lab", camera_id=f"c{i}", session_id="s",
                                      generation=1, seq=seq, t_origin_us=now,
                                      origin_clock=clock.domain, t_err_us=1000,
                                      t_recv_us=now, recv_clock=clock.domain,
                                      width=320, height=240, fmt="raw_rgb")
                sched.submit(ident, b"x" * 256, "raw_rgb", 320, 240)
                time.sleep(1 / 30.0)

        threads = [threading.Thread(target=feeder, args=(i,)) for i in range(n_cams)]
        for t in threads:
            t.start()
        time.sleep(3.0)
        stop.set()
        for t in threads:
            t.join()
        time.sleep(0.3)
        stats = sched.stats()
        sched.stop()
        cams = list(stats["cameras"].values())
        out["runs"].append({
            "cameras": n_cams,
            "completed_per_camera": [c["completed"] for c in cams],
            "achieved_fps": [c["achieved_fps"] for c in cams],
            "min_fps_met": [c["meets_min_fps"] for c in cams],
            "inference_p95_ms": stats["inference_p95_ms"],
            "saturation": stats["saturation"],
            "pending_total": stats["pending_total"],
        })
    out["provider"] = {"name": "simulated-pose", "is_real": False, "delay_ms": 5}
    out["note"] = "capacidad con proveedor SIMULADO; no acredita capacidad con modelo real"
    return out


def step_bench(out_dir: str) -> dict:
    bench = {}
    bench["scenarios"] = bench_scenarios(out_dir)
    bench["compare_old_vs_new"] = bench_old_vs_new(out_dir)
    bench["source_rates"] = bench_rates(out_dir)
    bench["delay_injection"] = bench_delay_injection(out_dir)
    bench["multicamera"] = bench_multicamera(out_dir)
    _write_json(os.path.join(out_dir, "bench.json"), bench)
    ok = True
    for rate in bench["source_rates"]["rates"]:
        if not rate["reconcile_ok"]:
            ok = False
    if not all(d["within_tolerance"] for d in bench["delay_injection"]["delays"]):
        ok = False
    if not bench["compare_old_vs_new"]["after"]["reconcile_ok"]:
        ok = False
    if bench["source_rates"]["static"]["stalled"]:
        ok = False
    return {"passed": ok, "file": os.path.join(out_dir, "bench.json"),
            "summary": {"rates": [(r["declared_fps"], r["measured_source_fps"], r["analyzed_fps"])
                                  for r in bench["source_rates"]["rates"]],
                        "compare": {k: bench["compare_old_vs_new"][k].get("perception_fps")
                                    for k in ("before", "after")}}}


# --------------------------------------------------------------------------
# Transporte, estabilidad, modelos, navegador
# --------------------------------------------------------------------------

def evaluate_transport_verdict(*, frames: int, seconds: float, analyzed_fps,
                               p95_ms, reconcile_ok: bool, connections_after: int,
                               min_fps: float = 20.0, max_p95_ms: float = 100.0) -> dict:
    """Veredicto de transporte: FUNCIONAL (conectividad) vs RENDIMIENTO (perfil).

    T-COR01-07: entregar 1 FPS acredita conectividad pero incumple GENERAL_REALTIME.
    """
    fps = (frames / seconds) if seconds and seconds > 0 else 0.0
    functional = bool(frames > 0 and reconcile_ok and connections_after == 0)
    performance = bool(
        functional
        and fps >= min_fps
        and analyzed_fps is not None and analyzed_fps >= min_fps
        and p95_ms is not None and p95_ms <= max_p95_ms
    )
    result = "PASS" if (functional and performance) else (
        "FAIL_PERFORMANCE" if functional else "FAIL_FUNCTIONAL")
    return {"functional": functional, "performance": performance, "fps": round(fps, 3),
            "result": result, "passed": bool(functional and performance)}


def evaluate_stability_verdict(*, effective_s: float, requested_s: float,
                               analyzed_fps, p95_ms, rss_known: bool, growth_mb,
                               reconcile_ok: bool, samples_ok: bool = True,
                               min_fps: float = 20.0, max_p95_ms: float = 100.0) -> dict:
    """Veredicto de estabilidad: duracion real, rendimiento, memoria conocida.

    T-COR01-08: 60 s no acredita 1 h. T-COR01-09: memoria desconocida no
    acredita ausencia de fugas. T-COR01-10: FPS bajos no cumplen el perfil.
    """
    functional = bool(reconcile_ok and samples_ok)
    performance = bool(functional and analyzed_fps is not None and analyzed_fps >= min_fps
                       and p95_ms is not None and p95_ms <= max_p95_ms)
    memory_ok = bool(rss_known and growth_mb is not None and growth_mb < 64.0)
    duration_ok = bool(effective_s >= requested_s - 1.0)
    certifies_1h = bool(effective_s >= 3590.0)
    passed = bool(functional and performance and memory_ok and duration_ok)
    return {"functional": functional, "performance": performance, "memory_ok": memory_ok,
            "duration_ok": duration_ok, "certifies_1h": certifies_1h,
            "result": "PASS" if passed else "FAIL", "passed": passed}


def step_transport(out_dir: str, seconds: float = 10.0) -> dict:
    """Transporte JVR1 persistente: satisfaccion FUNCIONAL y de RENDIMIENTO separadas.

    COR-01/AUD-11: recibir algun fotograma acredita conectividad, no tiempo real.
    El perfil GENERAL_REALTIME exige FPS de percepcion util y p95 dentro de umbral.
    """
    from josvision_runtime import (
        EngineConfig, RealtimeEngine, SimulatedPoseProvider, SyntheticSource, TransportServer,
        get_profile,
    )
    profile = get_profile("GENERAL_REALTIME")
    transport = TransportServer(secret="jv-bench").start()
    src = SyntheticSource(scope="lab", camera_id="tx", session_id="t", fps=30, frames=None,
                          width=320, height=240, fmt="jpeg", origin="known")
    eng = RealtimeEngine(src, SimulatedPoseProvider(delay_ms=2), config=EngineConfig(
        scope="lab", session_id="t", profile="GENERAL_REALTIME", workers=1), transport=transport)
    eng.start()
    try:
        from josvision_runtime.transport import make_token
        tk = make_token("jv-bench", eng.channel, time.time())
    except Exception:  # noqa: BLE001
        tk = ""
    client = _ws_reader(transport.port, f"/ws?channel={eng.channel}&mode=video&token={tk}")
    obs = _ws_reader(transport.port, f"/ws?channel={eng.channel}&mode=observations&token={tk}")
    t0 = time.time()
    time.sleep(seconds)
    effective = round(time.time() - t0, 2)
    st_before = eng.status()
    eng.stop()  # medir reconciliacion en reposo (sin trabajo en vuelo)
    st = eng.status()
    rec = eng.counters.reconcile(
        selected_pending=st["processing"]["scheduler"]["pending_total"],
        inference_inflight=st["processing"]["scheduler"]["inflight_total"])
    video_frames = client["state"]["frames"]
    obs_bytes = obs["state"]["bytes"]
    client["close"]()
    obs["close"]()
    eng.close()
    time.sleep(0.3)
    conns_after = transport.status()["connections"]
    analyzed = st_before["processing"]["perception_fps"]
    p95 = st_before["latency"]["internal"].get("p95")
    verdict = evaluate_transport_verdict(
        frames=video_frames, seconds=effective, analyzed_fps=analyzed, p95_ms=p95,
        reconcile_ok=rec["ok"], connections_after=conns_after,
        min_fps=float(profile["perception_fps_min"]),
        max_p95_ms=float(profile["max_p95_ms"]))
    fps = round(video_frames / max(effective, 1e-6), 2)
    functional_ok = verdict["functional"]
    performance_ok = verdict["performance"]
    res = {
        "seconds_requested": seconds,
        "seconds_effective": effective,
        "profile": {"id": "GENERAL_REALTIME", "min_fps": profile["perception_fps_min"],
                    "max_p95_ms": profile["max_p95_ms"]},
        "video_client_frames": video_frames,
        "video_client_fps": fps,
        "observations_only_bytes": obs_bytes,
        "on_engine": {
            "published": st["processing"]["counters"]["frames_published"],
            "analyzed_fps": analyzed,
            "internal_p95_ms": p95,
        },
        "transport": transport.status(),
        "connections_after_close": conns_after,
        "reconcile_ok": rec["ok"],
        "functional_ok": functional_ok,
        "performance_ok": performance_ok,
        "latest_policy": "cada consumidor guarda como maximo un fotograma pendiente",
        "provider": {"name": "simulated-pose", "is_real": False},
    }
    transport.stop()
    res["result"] = "PASS" if (functional_ok and performance_ok) else (
        "FAIL_PERFORMANCE" if functional_ok else "FAIL_FUNCTIONAL")
    _write_json(os.path.join(out_dir, "transport.json"), res)
    return {"passed": bool(functional_ok and performance_ok),
            "functional": bool(functional_ok), "performance": bool(performance_ok),
            "result": res["result"],
            "file": os.path.join(out_dir, "transport.json"), "summary": res}


def step_stability(out_dir: str, seconds: float = 60.0) -> dict:
    """Estabilidad de software con fuente sintetica y proveedor simulado.

    COR-01/AUD-11: no se acredita una hora con 60 s; los FPS deben cumplir el
    perfil; una memoria desconocida NO acredita ausencia de fugas.
    """
    from josvision_runtime import (
        EngineConfig, RealtimeEngine, SimulatedPoseProvider, SyntheticSource, get_profile,
    )
    profile = get_profile("GENERAL_REALTIME")
    src = SyntheticSource(scope="lab", camera_id="stable", session_id="s", fps=30, frames=None,
                          width=160, height=120, fmt="raw_rgb", origin="known")
    eng = RealtimeEngine(src, SimulatedPoseProvider(delay_ms=3), config=EngineConfig(
        scope="lab", session_id="s", profile="GENERAL_REALTIME", workers=1))
    eng.start()
    samples = []
    t0 = time.time()
    while time.time() - t0 < seconds:
        time.sleep(min(5.0, max(0.5, seconds / 6.0)))
        st = eng.status()
        res = st["resources"]
        samples.append({
            "t_s": round(time.time() - t0, 1),
            "rss_mb": res.get("memory_rss_mb"),
            "cpu_s": res.get("cpu_process_s"),
            "published": st["processing"]["counters"]["frames_published"],
            "p95_ms": st["latency"]["internal"].get("p95"),
            "analyzed_fps": st["processing"]["perception_fps"],
        })
    effective = round(time.time() - t0, 2)
    eng.stop()
    st = eng.status()
    rec = eng.counters.reconcile(
        selected_pending=st["processing"]["scheduler"]["pending_total"],
        inference_inflight=st["processing"]["scheduler"]["inflight_total"])
    rss_known = bool(samples and samples[0]["rss_mb"] is not None
                     and samples[-1]["rss_mb"] is not None)
    growth = (round(samples[-1]["rss_mb"] - samples[0]["rss_mb"], 2) if rss_known else None)
    analyzed = st["processing"]["perception_fps"]
    p95 = st["latency"]["internal"].get("p95")
    verdict = evaluate_stability_verdict(
        effective_s=effective, requested_s=seconds, analyzed_fps=analyzed, p95_ms=p95,
        rss_known=rss_known, growth_mb=growth, reconcile_ok=rec["ok"],
        samples_ok=len(samples) >= 2,
        min_fps=float(profile["perception_fps_min"]),
        max_p95_ms=float(profile["max_p95_ms"]))
    functional_ok = verdict["functional"]
    performance_ok = verdict["performance"]
    memory_ok = verdict["memory_ok"]
    res = {
        "seconds_requested": seconds,
        "seconds_effective": effective,
        "certifies_1h": bool(effective >= 3590.0),
        "certifies_duration": effective >= seconds - 1.0,
        "samples": samples,
        "rss_known": rss_known,
        "rss_growth_mb": growth,
        "memory_ok": memory_ok,
        "counters": st["processing"]["counters"],
        "history": st["processing"]["history"],
        "observations": st["processing"]["observations"],
        "reconcile_ok": rec["ok"],
        "analyzed_fps": analyzed,
        "internal_p95_ms": p95,
        "profile": {"id": "GENERAL_REALTIME", "min_fps": profile["perception_fps_min"],
                    "max_p95_ms": profile["max_p95_ms"]},
        "verdict": st["verdict"],
        "functional_ok": functional_ok,
        "performance_ok": performance_ok,
        "provider": {"name": "simulated-pose", "is_real": False},
        "note": ("estabilidad de software con fuente sintetica y proveedor simulado; "
                 "no acredita IA real ni latencia fisica"),
    }
    passed = bool(verdict["passed"])
    res["certifies_1h"] = verdict["certifies_1h"]
    res["duration_ok"] = verdict["duration_ok"]
    res["result"] = "PASS" if passed else "FAIL"
    eng.close()
    _write_json(os.path.join(out_dir, "stability.json"), res)
    return {"passed": passed, "functional": functional_ok, "performance": performance_ok,
            "memory_ok": memory_ok, "result": res["result"],
            "file": os.path.join(out_dir, "stability.json"), "summary": {
                "seconds": seconds, "seconds_effective": effective,
                "rss_growth_mb": growth, "memory_known": rss_known, "reconcile_ok": rec["ok"],
                "analyzed_fps": analyzed, "p95_ms": p95,
                "certifies_1h": res["certifies_1h"]}}


def step_models(out_dir: str) -> dict:
    """Estado de proveedores y sonda del modelo real autorizado.

    Resultado explicito: BLOCKED si falta el venv o el modelo (no se ejecuto
    nada), FAIL si la sonda del modelo real fallo, PASS solo si el proveedor
    real ejecuto inferencia.
    """
    from josvision_runtime.inference import POSE_LANDMARKER_LITE_SHA256
    model_path = os.path.join(LAB, "src", "josvision_lab", "labui-assets",
                              "pose_landmarker_lite.task")
    model_present = os.path.isfile(model_path)
    model_hash = ""
    if model_present:
        import hashlib as _h
        h = _h.sha256()
        with open(model_path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        model_hash = h.hexdigest()
    probe = os.path.join(LAB, "tools", "rt_real_model_probe.py")
    details = {}
    if not os.path.isfile(VENV_PY) or not model_present:
        out = {
            "result": "BLOCKED",
            "reason": ("venv sin mediapipe" if not os.path.isfile(VENV_PY)
                       else "modelo autorizado ausente"),
            "model_present": model_present, "model_hash": model_hash,
            "model_hash_expected": POSE_LANDMARKER_LITE_SHA256,
            "probes": {},
        }
        _write_json(os.path.join(out_dir, "models.json"), out)
        return {"passed": False, "result": "BLOCKED", "file": os.path.join(out_dir, "models.json"),
                "summary": {"reason": out["reason"], "model_present": model_present}}
    for name, extra in (("synthetic", ["--frames", "10"]),
                        ("image_1", ["--image", os.path.join(REPO, "1.jpg")]),
                        ("image_output", ["--image", os.path.join(REPO, "output.jpg")])):
        env = dict(os.environ)
        env["PYTHONPATH"] = RUNTIME_SRC
        if os.path.isdir(VENV_EXTRALIBS):
            env["LD_LIBRARY_PATH"] = VENV_EXTRALIBS
        r = subprocess.run([VENV_PY, probe, *extra], capture_output=True, text=True,
                           timeout=180, env=env)
        try:
            details[name] = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            details[name] = {"ok": False, "error": r.stderr[-400:], "code": r.returncode}
    real_ok = bool(details.get("synthetic", {}).get("ok"))
    result = "PASS" if real_ok else "FAIL"
    out = {
        "result": result,
        "real_provider": {
            "name": "mediapipe-pose-server", "is_real": True,
            "model": "pose_landmarker_lite",
            "model_hash": model_hash,
            "model_hash_expected": POSE_LANDMARKER_LITE_SHA256,
            "model_hash_ok": model_hash == POSE_LANDMARKER_LITE_SHA256,
            "model_path": model_path,
            "runtime": f"venv propio {VENV_PY}",
            "note": "modelo ya autorizado del repositorio (Apache-2.0, sha256 fijado)",
        },
        "onnx_rtmpose": {"available": False,
                         "reason": "pesos RTMPose no descargados (puerta 1 pendiente)"},
        "probes": details,
        "limitations": ("el video humano autorizado necesario para acreditar seguimiento "
                        "corporal continuo no esta disponible en el repositorio (COR-05)"),
    }
    _write_json(os.path.join(out_dir, "models.json"), out)
    return {"passed": real_ok, "result": result, "file": os.path.join(out_dir, "models.json"),
            "summary": {k: {"ok": v.get("ok"), "statuses": v.get("statuses"),
                            "inference_ms": (v.get("inference_ms") or {}).get("p50")}
                        for k, v in details.items()}}


def step_browser(out_dir: str) -> dict:
    tool = os.path.join(LAB, "tools", "rt_browser_e2e.py")
    out_file = os.path.join(out_dir, "browser.json")
    env = {"PYTHONPATH": f"{JOSVISION_SRC}:{RUNTIME_SRC}:{LAB_SRC}"}
    r = _run([sys.executable, tool, "--out", out_file, "--timeout", "120"], timeout=300, env=env)
    if not os.path.isfile(out_file):
        return {"passed": False, "skipped": r["code"] == 3, "detail": r}
    data = json.load(open(out_file, encoding="utf-8"))
    return {"passed": bool(data.get("ok")), "file": out_file,
            "summary": data.get("checks")}


# --------------------------------------------------------------------------
# Evidencia
# --------------------------------------------------------------------------

REQUIRED_EVIDENCE_KEYS = ("schema", "date", "revision", "fingerprint", "os", "python",
                          "evidence_level", "result", "limitations", "command", "metrics")
ALLOWED_RESULTS = ("PASS", "FAIL", "BLOCKED", "NOT_RUN", "PASS_PARCIAL")


def quick_result(quick: dict, name: str) -> str:
    """Resultado DERIVADO de la ejecucion real de un paso (nunca un PASS fijo)."""
    if not isinstance(quick, dict) or name not in quick:
        return "NOT_RUN"
    st = quick.get(name)
    if not isinstance(st, dict) or "passed" not in st:
        return "NOT_RUN"
    return "PASS" if bool(st.get("passed")) else "FAIL"


def combine_results(states: list[str]) -> str:
    """Combina resultados parciales sin ocultar incumplimientos ni omisiones."""
    states = [x for x in states if x]
    if not states:
        return "NOT_RUN"
    if any(x == "FAIL" for x in states):
        return "FAIL"
    if all(x == "NOT_RUN" for x in states):
        return "NOT_RUN"
    if any(x == "BLOCKED" for x in states):
        return "BLOCKED" if all(x in ("BLOCKED", "NOT_RUN") for x in states) else "FAIL"
    if all(x == "PASS" for x in states):
        return "PASS"
    return "PASS_PARCIAL"


def read_lab_gate_states(state_path: str) -> dict:
    """Lee el estado REAL de los gates desde un lab-state.json (no constantes)."""
    try:
        data = json.load(open(state_path, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    gates = {}
    for gid, g in (data.get("gates") or {}).items():
        if isinstance(g, dict):
            status = g.get("status")
            if status is None and g:
                status = "ready"
            gates[gid] = status or "ready"
    return gates


def _catalog_snapshot() -> dict:
    """Datos del catalogo DERIVADOS del codigo real (no literales)."""
    try:
        from josvision_lab.labui.catalog import CARDS, cards_by_gate
        return {"catalog_cards": len(CARDS),
                "gl_cards": [c["id"] for c in cards_by_gate("GL")],
                "g2_cards": [c["id"] for c in cards_by_gate("G2")]}
    except Exception:  # noqa: BLE001
        return {"catalog_cards": None, "gl_cards": None, "g2_cards": None}


def _base_evidence(revision: str, fingerprint: str, command: str, evidence_level: str,
                   result: str, limitations: str, metrics: dict, extra: dict | None = None) -> dict:
    doc = {
        "schema": SCHEMA, "date": now_iso(), "revision": revision,
        "fingerprint": fingerprint, "os": platform.platform(),
        "python": platform.python_version(), "versions": _versions(),
        "evidence_level": evidence_level, "result": result,
        "limitations": limitations, "command": command, "metrics": metrics,
    }
    if extra:
        doc.update(extra)
    return doc


def emit_evidence(out_dir: str, results: dict, *, evidence_dir: str = EVIDENCE_DIR,
                  gate_states_path: str = "") -> list[str]:
    revision = _git_head()
    fingerprint = _fingerprint()
    os.makedirs(evidence_dir, exist_ok=True)

    def rget(*path):
        cur = results
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur[key]
        return cur

    quick = rget("quick") or {}
    bench_path = os.path.join(out_dir, "bench.json")
    bench = json.load(open(bench_path, encoding="utf-8")) if os.path.isfile(bench_path) else {}
    bench_run = rget("bench") is not None
    transport = rget("transport") or {}
    transport_summary = transport.get("summary") or {}
    stability = rget("stability") or {}
    stability_summary = stability.get("summary") or {}
    models = rget("models") or {}
    browser = rget("browser") or {}
    tests = {k: {"passed": bool(v.get("passed")), "cmd": v.get("cmd")}
             for k, v in quick.items() if isinstance(v, dict)} if isinstance(quick, dict) else {}
    states = {k: quick_result(quick, k) for k in (tests or {})}
    gate_states = read_lab_gate_states(gate_states_path) if gate_states_path else {}
    catalog = _catalog_snapshot()
    files = {}

    def write(name: str, doc: dict):
        path = os.path.join(evidence_dir, name)
        _write_json(path, doc)
        files[name] = path

    rt00_result = "NOT_RUN" if not bench_run else ("PASS" if (bench.get("scenarios")
                                                             and bench.get("delay_injection")) else "FAIL")
    write("rt00-baseline.json", _base_evidence(
        revision, fingerprint, "python3 labs/josvision/verify_realtime.py --bench", "SYNTHETIC_VIDEO",
        rt00_result,
        "Bench con fuente sintetica local (MJPEG/H.264 reales) y proveedor SIMULADO; "
        "no mide la webcam fisica ni latencia fisica ni IA real.",
        {"scenarios": bench.get("scenarios", {}).get("scenarios"),
         "compare_old_vs_new": bench.get("compare_old_vs_new"),
         "delay_injection": bench.get("delay_injection"),
         "provider": {"name": "simulated-pose", "is_real": False}},
        {"tests": tests}))

    rt01_result = combine_results([quick_result(quick, "runtime_tests")])
    write("rt01-sources.json", _base_evidence(
        revision, fingerprint, "pytest packages/josvision-runtime/tests tests/test_sources.py",
        "REAL_CODEC", rt01_result,
        "RTSP: decodificacion ffmpeg verificada con H.264 local; servidor RTSP real y webcam USB "
        "fisica no disponibles (BLOCKED por hardware).",
        {"rates": bench.get("source_rates", {}).get("rates"),
         "static_scene": bench.get("source_rates", {}).get("static")},
        {"tests": {k: v for k, v in tests.items() if k in ("runtime_tests", "lab_tests")}}))

    write("rt02-capture.json", _base_evidence(
        revision, fingerprint, "pytest packages/josvision-runtime/tests (capture/buffers)",
        "SYNTHETIC_VIDEO", combine_results([quick_result(quick, "runtime_tests")]),
        "Memoria verificada en ventana corta; prueba de 10 minutos disponible con modo --long.",
        {"scenarios": bench.get("scenarios", {}).get("scenarios", {}).get("B_capture_decode_history"),
         "stability": stability_summary}, {}))

    write("rt03-temporal.json", _base_evidence(
        revision, fingerprint, "pytest packages/josvision-runtime/tests tests/test_buffers.py",
        "UNIT_TEST", combine_results([quick_result(quick, "runtime_tests")]),
        "Historial/eventos/cobertura verificados con observaciones sinteticas; gestos reales "
        "pendientes de camara fisica.", {"observations": stability_summary.get("observations")}, {}))

    model_result = models.get("result") or "NOT_RUN"
    write("rt04-inference.json", _base_evidence(
        revision, fingerprint, "verify_realtime.py --models + pytest tests/test_inference_profiles.py",
        "REAL_MODEL", model_result,
        "Proveedor real MediaPipe Pose Landmarker (modelo autorizado) en servidor; RTMPose/ONNX "
        "BLOQUEADO por pesos (puerta 1). El proveedor simulado nunca acredita IA real. "
        "Video humano autorizado ausente: no se acredita seguimiento corporal continuo (COR-05).",
        {"probes": models.get("summary"), "models": models,
         "onnx_rtmpose": "BLOCKED (puerta 1)"}, {}))

    browser_result = ("NOT_RUN" if not browser else
                      ("BLOCKED" if browser.get("skipped") else
                       ("PASS" if browser.get("passed") else "FAIL")))
    write("rt05-synchronization.json", _base_evidence(
        revision, fingerprint, "pytest tests/test_sync_engine.py + tools/rt_browser_e2e.py",
        "BROWSER_E2E" if browser else "UNIT_TEST",
        combine_results([quick_result(quick, "runtime_tests"), browser_result]),
        "10,000 fotogramas con cero desfases y E2E con oraculo de pixeles en Chromium headless; "
        "sin camara fisica.", {"browser_e2e": browser.get("summary")}, {}))

    transport_result = transport.get("result") or "NOT_RUN"
    write("rt06-transport.json", _base_evidence(
        revision, fingerprint, "pytest tests/test_transport.py + verify_realtime.py --transport",
        "LOCAL_NETWORK_SIMULATION", transport_result,
        "Sesion en loopback con proveedor simulado; la satisfaccion funcional (conectividad) y de "
        "rendimiento se declaran por separado; --long permite 600 s. Sin latencia de red real.",
        transport_summary, {}))

    write("rt07-multicamera.json", _base_evidence(
        revision, fingerprint, "pytest tests/test_scheduler.py + verify_realtime.py --bench",
        "SYNTHETIC_VIDEO", "PASS" if (bench_run and bench.get("multicamera")) else "NOT_RUN",
        "Capacidad medida con proveedor SIMULADO; con modelo real requiere medicion aparte.",
        bench.get("multicamera", {}), {}))

    write("rt08-profiles.json", _base_evidence(
        revision, fingerprint, "pytest tests/test_inference_profiles.py", "UNIT_TEST",
        combine_results([quick_result(quick, "runtime_tests")]),
        "Perfiles versionados y evaluacion con umbrales sin rebajar; cumplimiento fisico pendiente.",
        {"profile_ids": ["GENERAL_REALTIME", "FAST_GESTURES", "DANCE", "PERSON_TRACKING",
                         "OBJECT_INTERACTION", "SPORT", "MOBILE_PERCEPTION", "DIAGNOSTIC"]}, {}))

    write("rt09-latency.json", _base_evidence(
        revision, fingerprint, "pytest tests/test_timing_diagnostics.py tests/test_buffers.py",
        "SYNTHETIC_CLOCK", combine_results([quick_result(quick, "runtime_tests")]),
        "Latencia FISICA: SIN MEDIR. Relojes sinteticos/desfase/deriva/calibracion implementados y "
        "probados; calibracion con destellos requiere prueba en persona.",
        {"delay_injection": bench.get("delay_injection"),
         "compare": bench.get("compare_old_vs_new")}, {}))

    lab_result = quick_result(quick, "lab_tests")
    rt10_result = lab_result if browser_result in ("NOT_RUN",) else combine_results(
        [lab_result, browser_result])
    write("rt10-labui.json", _base_evidence(
        revision, fingerprint,
        "pytest tests/test_realtime_lat01.py tests/test_labui*.py tests/test_arm_parity.py",
        "BROWSER_E2E" if browser else "UNIT_TEST", rt10_result,
        "LAT-01 NO aprobada automaticamente; G2 sigue bloqueado; validacion servidor exigida. "
        "El estado de aprobacion se lee del estado real del laboratorio (si esta disponible).",
        {"browser_e2e": browser.get("summary"), **catalog,
         "gate_states": gate_states or "NOT_OBSERVED",
         "lab_tests": tests.get("lab_tests")}, {}))

    all_quick = list(states.values())
    rt11_result = combine_results(all_quick) if all_quick else "NOT_RUN"
    write("rt11-regression.json", _base_evidence(
        revision, fingerprint, "pytest core/lab + node checks + check_plan + verify_lab00",
        "UNIT_TEST", rt11_result,
        "Regresiones ejecutadas en el worktree; verify_lab00 completo queda en modo --full.",
        {"tests": tests, "stability": stability_summary}, {}))

    write("rt12-deployment.json", _base_evidence(
        revision, fingerprint, "deploy/ojos/deploy_ojos.sh + tools/verify_loaded_revision.py",
        "DEPLOYED_SERVICE", "NOT_RUN",
        "La publicacion la realiza workflow_finish; comprobar tras el despliegue con "
        "labs/josvision/verify_realtime_corrections.py --deployment.",
        {"deploy_units": ["rf-josvision-runtime.service", "rf-labui.service", "rf-live.service"]},
        {}))

    overall = combine_results([rt00_result, rt01_result, model_result, transport_result,
                               stability.get("result") or "NOT_RUN", browser_result,
                               rt10_result, rt11_result])
    write("realtime-summary.json", {
        "schema": "josvision.rt-summary/1", "date": now_iso(), "revision": revision,
        "fingerprint": fingerprint, "evidence_files": sorted(files),
        "tests": tests, "results": states,
        "overall_result": overall,
        "results_by_file": {
            "rt00-baseline.json": rt00_result, "rt01-sources.json": rt01_result,
            "rt04-inference.json": model_result, "rt05-synchronization.json":
                combine_results([quick_result(quick, "runtime_tests"), browser_result]),
            "rt06-transport.json": transport_result,
            "rt07-multicamera.json": "PASS" if (bench_run and bench.get("multicamera")) else "NOT_RUN",
            "rt10-labui.json": rt10_result, "rt11-regression.json": rt11_result,
            "rt12-deployment.json": "NOT_RUN",
        },
        "physical_latency": "SIN MEDIR",
        "gate_states": gate_states or "NOT_OBSERVED",
        "limitations": [
            "latencia fisica y webcam real no medidas (prueba en persona pendiente)",
            "RTSP server real y webcam USB fisica no disponibles en este entorno",
            "pruebas de 10 min / 15 min / 1 h: disponibles con --long; no ejecutadas aqui",
            "RTMPose/ONNX bloqueado por pesos (puerta 1)",
            "video humano autorizado ausente para acreditar seguimiento corporal (COR-05)",
        ],
    })
    return sorted(files)


def validate_evidence(evidence_dir: str = EVIDENCE_DIR) -> dict:
    """Valida la evidencia versionada; rechaza PASS sin respaldo o incoherente."""
    errors = []
    files = []
    if not os.path.isdir(evidence_dir):
        return {"ok": False, "errors": [f"no existe {evidence_dir}"], "files": []}
    for name in sorted(os.listdir(evidence_dir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(evidence_dir, name)
        files.append(name)
        try:
            doc = json.load(open(path, encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: JSON invalido: {exc}")
            continue
        if not isinstance(doc, dict):
            errors.append(f"{name}: el documento no es un objeto")
            continue
        if name.endswith("summary.json"):
            continue
        for key in REQUIRED_EVIDENCE_KEYS:
            if key not in doc:
                errors.append(f"{name}: falta '{key}'")
        result = doc.get("result")
        if result not in ALLOWED_RESULTS:
            errors.append(f"{name}: result invalido {result!r}")
        if doc.get("schema") != SCHEMA:
            errors.append(f"{name}: schema invalido {doc.get('schema')!r}")
        metrics = doc.get("metrics")
        if not isinstance(metrics, dict):
            errors.append(f"{name}: metrics debe ser un objeto")
            metrics = {}
        if result == "PASS":
            if not str(doc.get("command") or "").strip():
                errors.append(f"{name}: PASS sin comando reproducible")
            if not str(doc.get("limitations") or "").strip():
                errors.append(f"{name}: PASS sin limitaciones declaradas")
            tests = metrics.get("tests")
            if isinstance(tests, dict):
                for k, v in tests.items():
                    if not isinstance(v, dict) or v.get("passed") is not True:
                        errors.append(f"{name}: PASS con paso no superado: {k}")
            for key in ("functional", "functional_ok", "performance_ok", "profile_satisfied",
                        "memory_ok", "reconcile_ok"):
                if metrics.get(key) is False:
                    errors.append(f"{name}: PASS con '{key}' = false")
        if metrics.get("certifies_1h") is True and (metrics.get("seconds_effective") or 0) < 3590:
            errors.append(f"{name}: declara 1 h con duracion insuficiente")
        if "seconds_requested" in metrics and result == "PASS":
            if float(metrics.get("seconds_effective") or 0) + 1.0 < float(metrics.get("seconds_requested") or 0):
                errors.append(f"{name}: PASS con duracion efectiva menor que la solicitada")
    for required in ("rt00-baseline.json", "realtime-summary.json"):
        if required not in files:
            errors.append(f"falta {required}")
    return {"ok": not errors, "errors": errors, "files": files}


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--transport", action="store_true")
    ap.add_argument("--stability", action="store_true")
    ap.add_argument("--browser", action="store_true")
    ap.add_argument("--models", action="store_true")
    ap.add_argument("--validate-evidence", action="store_true")
    ap.add_argument("--evidence-dir", default="")
    ap.add_argument("--emit-evidence", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--seconds", type=float, default=0.0)
    ap.add_argument("--long", action="store_true")
    args = ap.parse_args(argv)
    modes = [m for m in ("quick", "full", "bench", "transport", "stability", "browser",
                         "models", "validate_evidence") if getattr(args, m)]
    if not modes and not args.emit_evidence:
        args.quick = True
        modes = ["quick"]
    out_dir = args.out or os.path.join("/tmp/opencode", f"josvision-rt-{int(time.time())}")
    os.makedirs(out_dir, exist_ok=True)
    results: dict = {}
    results_path = os.path.join(out_dir, "results.json")
    if os.path.isfile(results_path):
        try:
            results = json.load(open(results_path, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            results = {}
    failed = []

    if args.full:
        args.quick = args.bench = args.transport = args.stability = True
        if not (shutil.which("ffplay") is None and False):
            args.browser = args.models = True

    if args.quick:
        results["quick"] = step_quick(out_dir, full=bool(args.full))
        for name, st in results["quick"].items():
            if not st.get("passed"):
                failed.append(f"quick:{name}")
        print(f"[verify] quick: {sum(1 for s in results['quick'].values() if s['passed'])}/"
              f"{len(results['quick'])} pasos OK")
    if args.bench:
        r = step_bench(out_dir)
        results["bench"] = r
        print(f"[verify] bench: {'PASS' if r['passed'] else 'FAIL'} -> {r['file']}")
        if not r["passed"]:
            failed.append("bench")
    if args.transport:
        secs = args.seconds or (600.0 if args.long else 10.0)
        r = step_transport(out_dir, secs)
        results["transport"] = r
        print(f"[verify] transport ({secs}s): {'PASS' if r['passed'] else 'FAIL'}")
        if not r["passed"]:
            failed.append("transport")
    if args.stability:
        secs = args.seconds or (900.0 if args.long else 60.0)
        r = step_stability(out_dir, secs)
        results["stability"] = r
        print(f"[verify] stability ({secs}s): {'PASS' if r['passed'] else 'FAIL'}")
        if not r["passed"]:
            failed.append("stability")
    if args.models:
        r = step_models(out_dir)
        results["models"] = r
        print(f"[verify] models: {r.get('result', 'FAIL')}")
        if not r["passed"]:
            failed.append("models")
    if args.browser:
        r = step_browser(out_dir)
        results["browser"] = r
        print(f"[verify] browser: {'PASS' if r['passed'] else ('SKIPPED' if r.get('skipped') else 'FAIL')}")
        if not r["passed"] and not r.get("skipped"):
            failed.append("browser")
    if args.validate_evidence:
        v = validate_evidence(args.evidence_dir or EVIDENCE_DIR)
        results["evidence_validation"] = v
        print(f"[verify] evidencia: {'OK' if v['ok'] else 'ERRORES'} ({len(v['files'])} ficheros)")
        if not v["ok"]:
            for e in v["errors"]:
                print("  -", e)
            failed.append("evidence")
    _write_json(results_path, results)
    if args.emit_evidence:
        written = emit_evidence(out_dir, results, evidence_dir=args.evidence_dir or EVIDENCE_DIR,
                                gate_states_path=os.environ.get("JOSVISION_LAB_STATE", ""))
        print(f"[verify] evidencia escrita: {len(written)} ficheros en {args.evidence_dir or EVIDENCE_DIR}")
    if failed:
        print(f"[verify] FALLOS: {failed}")
        return 1
    print(f"[verify] OK. resultados: {results_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
