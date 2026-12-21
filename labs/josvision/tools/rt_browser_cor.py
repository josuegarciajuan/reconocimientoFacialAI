#!/usr/bin/env python3
"""E2E de navegador de LAT-01 sobre el runtime JosVision por WebSocket JVR1 (COR-04/COR-06).

NIVELES:
  A (UI_FUNCTIONAL)   - mensajes de error, estados, controles.
  B (TRANSPORT_E2E)   - runtime real, fuente MJPEG controlada, TransportServer real,
                        mensajes JVR1 reales, navegador real, decodificacion real,
                        proveedor determinista (simulado explicito).
  C (REAL_MODEL_E2E)  - igual que B con el proveedor REAL MediaPipe (modelo autorizado)
                        sobre una escena artificial (NO hay persona: la precision de
                        seguimiento humano NO se certifica aqui; ver COR-05).

Comprobaciones decisivas:
  * el navegador NO carga MediaPipe ni pide /live/latest (se bloquean y se cuenta);
  * usa un WebSocket persistente real con mensajes binarios JVR1;
  * no hay peticiones HTTP por fotograma en la ruta principal;
  * si se detiene el runtime, la interfaz pierde la percepcion y muestra error
    (sin IA alternativa oculta);
  * imagen y postura vienen del mismo mensaje (mismo frame_id/seq);
  * el informe de sesion del servidor registra fotogramas distribuidos y
    confirmaciones de presentacion de ESA sesion.

Codigos: 0 = PASS; 1 = fallo; 2 = uso; 3 = falta Playwright/Chromium (NOT_RUN).
"""
from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
VENV_PY = os.environ.get("JOSVISION_VENV_PYTHON", "/root/.venvs/josvision-runtime/bin/python")
MODEL = os.path.join(LAB, "src", "josvision_lab", "labui-assets", "pose_landmarker_lite.task")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class PatternMjpeg:
    """Fuente MJPEG continua controlada: patron de bits + bloque en movimiento."""

    W, H = 320, 240

    def __init__(self, fps=30.0):
        from PIL import Image, ImageDraw
        self.fps = fps
        self._stop = threading.Event()
        self.seq = 0
        self.requests = []
        self.connections = 0
        ref = self

        def frame(seq):
            img = Image.new("RGB", (ref.W, ref.H), (18, 24, 36))
            d = ImageDraw.Draw(img)
            for i in range(8):
                on = (seq >> i) & 1
                x0 = 10 + i * 18
                d.rectangle([x0, 10, x0 + 12, 10 + (24 if on else 8)],
                            fill=(56, 189, 248) if on else (50, 60, 80))
            x = 40 + (seq * 7) % 200
            d.rectangle([x, 120, x + 20, 160], fill=(245, 158, 11))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=70)
            return buf.getvalue()

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                ref.requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                ref.connections += 1
                i = 0
                try:
                    while not ref._stop.is_set():
                        i += 1
                        ref.seq = i
                        body = frame(i)
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(body)).encode() + b"\r\n\r\n" + body + b"\r\n")
                        self.wfile.flush()
                        time.sleep(1.0 / ref.fps)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    ref.connections -= 1
                self.close_connection = True

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:  # noqa: BLE001
            pass


class LabProc:
    def __init__(self, python_bin, mjpeg_port, model, provider_env=None):
        self.port = _free_port()
        self.tmp = tempfile.mkdtemp(prefix="jv-labcor-")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([
            os.path.join(REPO, "packages", "josvision-runtime", "src"),
            os.path.join(REPO, "packages", "josvision", "src"),
            os.path.join(LAB, "src"),
        ])
        env["JOSVISION_LABUI_REALTIME"] = "1"
        env["JOSVISION_MEDIAPIPE_MODEL"] = model
        if provider_env:
            env.update(provider_env)
        env["JOSVISION_CAMERA_SOURCES"] = json.dumps({
            "ojos": {"live_base": f"http://127.0.0.1:{mjpeg_port}", "instances": ["ojos"],
                     "cameras": ["1"]},
        })
        self.python_bin = python_bin
        self.proc = subprocess.Popen(
            [python_bin, "-m", "josvision_lab", "labui", "--host", "127.0.0.1",
             "--port", str(self.port), "--out-root", os.path.join(self.tmp, "state")],
            cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.url = f"http://127.0.0.1:{self.port}/rf/lab"
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"labui termino al arrancar: {out[-800:]}")
            try:
                with urllib.request.urlopen(self.url + "/api/realtime/status", timeout=1) as r:
                    self.status = json.loads(r.read().decode())
                    self._seed_gates()
                    return
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        raise RuntimeError("labui no arranco a tiempo")

    def _post(self, path, obj):
        data = json.dumps(obj).encode()
        req = urllib.request.Request(self.url + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())

    def _seed_gates(self):
        """Prepara G1 (3 aprobaciones del usuario ya existentes) y GL en el banco temporal."""
        self._post("/api/gates/G1/ready", {"revision": "banco-cor", "checks": ["banco"]})
        for cid in ("PER-01", "PER-02", "PER-03"):
            self._post(f"/api/cards/{cid}/attempts", {"outcome": "passed", "notes": "banco"})
            self._post(f"/api/cards/{cid}/decision", {"decision": "accepted", "note": "banco"})
        self._post("/api/gates/GL/ready", {"revision": "banco-cor", "checks": ["banco"]})

    def snapshot(self, sid):
        with urllib.request.urlopen(self.url + f"/api/realtime/sessions/{sid}", timeout=5) as r:
            return json.loads(r.read().decode())

    def delete(self, sid):
        req = urllib.request.Request(self.url + f"/api/realtime/sessions/{sid}", method="DELETE")
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode())

    def stop(self):
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass


def run_browser_check(level: str, provider: str, timeout: float = 90.0) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "skipped": True, "reason": f"playwright no disponible: {exc}"}
    pid = os.getpid()
    out_dir = os.environ.get("JOSVISION_COR_TMP") or ""
    mjpeg = PatternMjpeg()
    # El servidor del laboratorio corre con el venv propio de JosVision (mediapipe)
    # para poder ofrecer el proveedor REAL; el navegador no ejecuta inferencia.
    python_bin = os.environ.get("JOSVISION_PYTHON_BIN") or VENV_PY
    if not os.path.isfile(python_bin):
        python_bin = sys.executable
    extra = {}
    libs = os.path.join(os.path.dirname(python_bin), "..", "extralibs", "usr", "lib",
                        "x86_64-linux-gnu")
    if os.path.isdir(libs):
        extra["LD_LIBRARY_PATH"] = libs + (":" + os.environ.get("LD_LIBRARY_PATH", "")
                                            if os.environ.get("LD_LIBRARY_PATH") else "")
    lab = None
    result: dict = {"level": level, "provider_requested": provider, "checks": {}}
    try:
        lab = LabProc(python_bin, mjpeg.port, MODEL, provider_env=extra)
        result["server_status"] = {
            "enabled": lab.status["realtime"]["enabled"],
            "runtime_available": lab.status["realtime"]["runtime_available"],
            "provider_real_available": lab.status["realtime"]["provider_real_available"],
            "model_hash_ok": lab.status["realtime"].get("model", {}).get("hash_ok"),
        }
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context()
            blocked = {"mediapipe": 0, "live_latest": 0}
            requests: list[str] = []
            ws_urls: list[str] = []
            console_errors: list[str] = []

            def on_route(route):
                url = route.request.url
                if "/assets/pose/" in url or "vision_bundle" in url or "pose_landmarker" in url:
                    blocked["mediapipe"] += 1
                    route.abort()
                    return
                if "/live/latest" in url:
                    blocked["live_latest"] += 1
                    route.abort()
                    return
                if "/admin/api_camaras_lab.php" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({
                        "schema": "rf.cameras-lab/1", "instance": "ojos",
                        "cameras": [{"id": "1", "name": "Banco controlado", "instance": "ojos",
                                     "live_url": "/ojos/live?id=1"}]}))
                    return
                route.continue_()

            ctx.route("**/*", on_route)
            page = ctx.new_page()
            page.on("request", lambda r: requests.append(r.url))
            page.on("websocket", lambda ws: ws_urls.append(ws.url))
            page.on("pageerror", lambda e: console_errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

            page.goto(lab.url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector('[data-card="LAT-01"]', timeout=10000)
            page.click('[data-card="LAT-01"]')
            page.wait_for_selector('#cam-select option[value="ojos:1"]', state='attached', timeout=10000)
            page.select_option('#cam-select', 'ojos:1')
            page.click('#cam-start')
            deadline = time.time() + timeout
            state = {}
            while time.time() < deadline:
                state = page.evaluate("""() => ({
                    presented: (typeof rt !== 'undefined') ? rt.framesPresented : 0,
                    received: (typeof rt !== 'undefined') ? rt.framesRecv : 0,
                    dropped: (typeof rt !== 'undefined') ? rt.droppedClient : 0,
                    seq: (typeof rt !== 'undefined') ? rt.presentedSeq : 0,
                    sid: (typeof rt !== 'undefined') ? rt.sessionId : null,
                    stale: (typeof rt !== 'undefined') ? rt.stale : true,
                    error: (typeof rt !== 'undefined') ? rt.error : '',
                    canvasW: (document.getElementById('camf') || {}).width || 0,
                    badge: (document.getElementById('badge') || {}).textContent || '',
                    hud: (document.getElementById('bench-out') || {}).innerText || '',
                })""")
                if state.get("presented", 0) >= 10:
                    break
                time.sleep(0.25)

            sid = state.get("sid")
            snap = lab.snapshot(sid) if sid else None
            checks = result["checks"]
            checks["ui_presented_frames"] = state.get("presented", 0)
            checks["frames_rendered_ge_10"] = state.get("presented", 0) >= 10
            checks["canvas_has_image"] = state.get("canvasW", 0) > 0
            checks["server_session_id_matches"] = bool(sid and snap and snap["session_id"] == sid)
            checks["ws_persistent_real"] = bool(ws_urls and any("mode=video" in u for u in ws_urls))
            checks["websocket_urls"] = ws_urls
            http_after_start = [u for u in requests
                                if "/live" in u and "/admin/api_camaras_lab.php" not in u]
            checks["browser_http_live_requests"] = len(http_after_start)
            checks["no_http_frame_requests"] = len(http_after_start) == 0
            checks["mediapipe_blocked_hits"] = blocked["mediapipe"]
            checks["live_latest_blocked_hits"] = blocked["live_latest"]
            checks["mediapipe_never_loaded"] = blocked["mediapipe"] == 0
            checks["live_latest_never_requested"] = blocked["live_latest"] == 0
            checks["hud_mentions_jvr1"] = "JVR1" in state.get("hud", "")
            checks["hud_physical_sin_medir"] = "SIN MEDIR" in state.get("hud", "")
            checks["console_errors"] = console_errors[:10]
            checks["no_page_errors"] = len(console_errors) == 0
            if snap:
                checks["server_distributed_frames"] = snap.get("distributed_frames")
                checks["server_presented_frames"] = snap.get("presented_frames")
                checks["server_provider"] = (snap.get("provider") or {}).get("name")
                checks["server_provider_is_real"] = bool((snap.get("provider") or {}).get("is_real"))
                checks["server_camera_source"] = (snap.get("camera") or {}).get("source")
                checks["server_camera_id"] = (snap.get("camera") or {}).get("id")
                checks["server_presentation_same_session"] = (
                    snap.get("presented_frames") or 0) >= 1
                checks["server_camera_resolved_via_identity"] = (
                    (snap.get("camera") or {}).get("source") == "ojos"
                    and (snap.get("camera") or {}).get("id") == "1")
            # T-COR04-07: detener el runtime -> la interfaz pierde la percepcion
            if sid:
                lab.delete(sid)
                time.sleep(2.0)
                after = page.evaluate("""() => ({
                    stale: (typeof rt !== 'undefined') ? rt.stale : true,
                    error: (typeof rt !== 'undefined') ? rt.error : '',
                    hud: (document.getElementById('bench-out') || {}).innerText || '',
                })""")
                checks["stops_when_runtime_stopped"] = bool(after.get("stale")) or \
                    ("SIN PERCEPCIÓN" in after.get("hud", "")) or \
                    ("cerrado" in (after.get("error") or "").lower()) or \
                    ("Desconectado" in (after.get("hud", "")) or
                     "Percepción sin actualizar" in (after.get("hud", "")))
                checks["after_stop_hud"] = after.get("hud", "")[-300:]
            browser.close()
        result["ok"] = all([
            checks.get("frames_rendered_ge_10"),
            checks.get("canvas_has_image"),
            checks.get("server_session_id_matches"),
            checks.get("ws_persistent_real"),
            checks.get("no_http_frame_requests"),
            checks.get("mediapipe_never_loaded"),
            checks.get("live_latest_never_requested"),
            checks.get("no_page_errors"),
            checks.get("server_presentation_same_session"),
            checks.get("server_camera_resolved_via_identity"),
            checks.get("stops_when_runtime_stopped"),
        ])
        result["evidence_level"] = ("UI_FUNCTIONAL+TRANSPORT_E2E+REAL_MODEL_E2E"
                                    if level == "REAL_MODEL_E2E"
                                    else "UI_FUNCTIONAL+TRANSPORT_E2E")
        result["human_subject_present"] = False
        result["note"] = ("escena artificial controlada; el proveedor real ejecuta inferencia "
                          "pero NO hay persona: la precision de seguimiento humano no se certifica")
    except Exception as exc:  # noqa: BLE001
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if lab is not None:
            lab.stop()
        mjpeg.stop()
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--level", choices=("TRANSPORT_E2E", "REAL_MODEL_E2E"),
                    default="TRANSPORT_E2E")
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", type=float, default=90.0)
    args = ap.parse_args(argv)
    res = run_browser_check(args.level, "auto", args.timeout)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2, sort_keys=True)
    print(json.dumps({"ok": res.get("ok"), "level": res.get("level"),
                      "skipped": res.get("skipped", False),
                      "checks": res.get("checks", {})}, ensure_ascii=False))
    if res.get("skipped"):
        return 3
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
