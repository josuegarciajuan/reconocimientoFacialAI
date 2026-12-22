"""Servidor local de la UI de laboratorio en ``/rf/lab`` (solo 127.0.0.1).

Rutas:
  GET  /rf/lab                         catálogo A + banco visual C
  GET  /rf/lab/api/status              catálogo, gates, estados, intentos y entorno
  GET  /rf/lab/api/cards/<id>          detalle de una tarjeta
  POST /rf/lab/api/gates/<id>/ready    OpenCode habilita el gate actual tras verificar
  POST /rf/lab/api/cards/<id>/attempts registra un intento visual
  POST /rf/lab/api/cards/<id>/decision aprobación o rechazo manuales
  POST /rf/lab/api/cards/<id>/invalidate invalida una aprobación por cambio relevante

No sirve archivos del repositorio ni ejecuta pytest/verificadores. Las pruebas técnicas
se ejecutan desde OpenCode; esta UI enseña y registra resultados observables.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import LabError, LabStore, default_state_path
from .ui import HTML
from .calibration_ui import HTML as CALIBRATION_HTML
from ..realtime import (
    CameraResolver, ProviderNotAvailableError, RuntimeRegistry, RuntimeService,
    RuntimeUnavailableError, make_screen_loopback_calibration,
    validate_physical_calibration,
)
from .. import versioning

PREFIX = "/rf/lab"
OUT_ROOT_DEFAULT = "/tmp/opencode/josvision-labui"
MAX_BODY = 1_048_576

# Banco de pose en el navegador: reglas puras (bench.js) y assets de MediaPipe
# alojados en el propio servidor (sin CDN). Solo se sirve lo listado aquí.
BENCH_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench.js")
POSE_ASSETS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "labui-assets")
)
POSE_ASSETS = {
    "manifest.json": "application/json; charset=utf-8",
    "LICENSE": "text/plain; charset=utf-8",
    "vision_bundle.mjs": "text/javascript; charset=utf-8",
    "vision_wasm_internal.js": "text/javascript; charset=utf-8",
    "vision_wasm_internal.wasm": "application/wasm",
    "pose_landmarker_lite.task": "application/octet-stream",
}


def pose_assets_ready() -> bool:
    """True si los assets del banco de pose están presentes en el checkout."""
    for name in POSE_ASSETS:
        if not os.path.isfile(os.path.join(POSE_ASSETS_DIR, name)):
            return False
    return True


def find_repo_root() -> str | None:
    env = os.environ.get("JOSVISION_REPO_ROOT")
    if env and os.path.isfile(os.path.join(env, "labs", "josvision", "verify_lab00.py")):
        return os.path.abspath(env)
    cur = os.path.abspath(os.path.dirname(__file__))
    for _ in range(8):
        if os.path.isfile(os.path.join(cur, "labs", "josvision", "verify_lab00.py")):
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return None


def _git_revision(repo_root: str | None) -> str:
    if not repo_root:
        return ""
    try:
        out = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


class LabApp:
    """Capa de aplicación sin HTTP, reutilizable desde pruebas."""

    def __init__(self, ctx: dict):
        self.ctx = ctx
        self.registry = RuntimeRegistry()
        # Revision REALMENTE cargada al arrancar el proceso (no se relee por peticion).
        self.loaded = versioning.capture_loaded(ctx.get("repo_root"))
        # Cliente loopback del servicio autonomo rf-josvision-runtime. La UI NO
        # aloja motor, fuentes ni transporte propios: solo consume leases.
        self.realtime = RuntimeService(
            self.registry, repo_root=ctx.get("repo_root"),
            enabled=bool(ctx.get("realtime_enabled")),
            mediapipe_model=ctx.get("mediapipe_model"),
            revision=self.loaded.get("revision") or "",
            runtime_url=ctx.get("runtime_url"),
        )
        self.store = LabStore(default_state_path(ctx["out_root"]), runtime=self.registry)

        # Endpoint WebSocket para el consumidor visual (JVR1) a traves de esta UI.
        # El navegador solo recibe la ruta relativa, el canal y un token HMAC por
        # lease; el puerto interno del transporte nunca se expone.
        self.ws_path = "/rf/lab/ws"

    def proxy_websocket(self, handler) -> None:
        from urllib.parse import parse_qs, urlsplit
        u = urlsplit(handler.path)
        params = parse_qs(u.query)
        channel = (params.get("channel") or [""])[0]
        lease_id = (params.get("lease_id") or [""])[0]
        if not lease_id:
            handler._send(403, b"lease_id requerido para el proxy WebSocket",
                          "text/plain; charset=utf-8")
            return
        target = self.realtime.transport_target(channel, lease_id)
        if target is None:
            # Nunca proxy abierto: solo lease exacta vigente y puerto autorizado.
            handler._send(403, b"lease sin vigencia exacta o destino no autorizado",
                          "text/plain; charset=utf-8")
            return
        host, port = target
        if host != "127.0.0.1" or not isinstance(port, int) or port <= 0:
            handler._send(403, b"destino de transporte no autorizado",
                          "text/plain; charset=utf-8")
            return
        upgrade = (handler.headers.get("Upgrade") or "").lower()
        if upgrade != "websocket":
            handler._send(426, b"se requiere Upgrade: websocket", "text/plain; charset=utf-8")
            return
        query = ""
        if "?" in handler.path:
            query = handler.path.split("?", 1)[1]
        target_path = "/ws" + (("?" + query) if query else "")
        lines = [f"GET {target_path} HTTP/1.1"]
        for k, v in handler.headers.items():
            lines.append(f"{k}: {v}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        try:
            upstream = socket.create_connection((host, port), timeout=5)
        except OSError:
            handler._send(502, b"transporte no disponible", "text/plain; charset=utf-8")
            return
        try:
            upstream.sendall(raw)
        except OSError:
            upstream.close()
            handler._send(502, b"transporte rechazo la conexion", "text/plain; charset=utf-8")
            return
        client = handler.connection
        handler.close_connection = True

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(upstream, client), daemon=True)
        t.start()
        pump(client, upstream)
        t.join(timeout=2.0)
        try:
            upstream.close()
        except OSError:
            pass
    def env(self) -> dict:
        loaded_check = versioning.compare_loaded(self.loaded, self.ctx.get("repo_root"))
        return {
            "python": self.ctx.get("python") or sys.executable,
            "repo_root": self.ctx.get("repo_root"),
            "model": self.ctx.get("model"),
            "model_ready": bool(self.ctx.get("model")),
            "camera": self.ctx.get("camera"),
            "profile": self.ctx.get("profile"),
            "out_root": self.ctx.get("out_root"),
            "revision": _git_revision(self.ctx.get("repo_root")),
            "loaded": self.loaded,
            "loaded_check": loaded_check,
            "url": self.ctx.get("url"),
            "realtime": self.realtime.status(),
            "pose": {
                "client": True,
                "assets_ready": pose_assets_ready(),
                "library": "@mediapipe/tasks-vision 1.5.0",
                "model": "pose_landmarker_lite",
                "in_browser": True,
            },
        }

    def status(self) -> dict:
        return self.store.status(self.env())


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_asset(self, path: str, ctype: str):
        """Sirve un asset del banco de pose (solo loopback, lista cerrada)."""
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self._send(404, b"asset no encontrado", "text/plain; charset=utf-8")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, exc: LabError):
        self._json(exc.status, {"error": {"code": exc.code, "message": exc.message}})

    def _read_body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise LabError("BODY_INVALID", "Content-Length inválido", 400)
        if n < 0 or n > MAX_BODY:
            raise LabError("BODY_TOO_LARGE", "Cuerpo JSON demasiado grande", 413)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise LabError("BODY_INVALID", "Cuerpo JSON inválido", 400)
        if not isinstance(obj, dict):
            raise LabError("BODY_INVALID", "Se esperaba un objeto JSON", 400)
        return obj

    def do_GET(self):
        app = self.server.labui
        path = self.path.split("?", 1)[0]
        try:
            if path in (PREFIX, PREFIX + "/"):
                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == PREFIX + "/calibrate":
                self._send(200, CALIBRATION_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == PREFIX + "/api/calibration/latest":
                from urllib.parse import parse_qs, urlsplit
                qs = parse_qs(urlsplit(self.path).query)
                def q(k: str) -> str:
                    return str((qs.get(k) or [""])[0])
                cal_latest = app.store.latest_calibration(
                    camera={"source": q("source"), "instance": q("instance"), "id": q("id")},
                    profile={"id": q("profile_id") or q("profile"),
                             "version": q("profile_version") or q("version")},
                    revision=q("revision"))
                self._json(200, {"ok": True, "calibration": cal_latest})
            elif path == PREFIX + "/assets/bench.js":
                self._send_asset(BENCH_JS, "text/javascript; charset=utf-8")
            elif path.startswith(PREFIX + "/assets/pose/"):
                name = path[len(PREFIX + "/assets/pose/"):]
                ctype = POSE_ASSETS.get(name)
                if ctype is None:
                    self._send(404, b"asset no encontrado", "text/plain; charset=utf-8")
                else:
                    self._send_asset(os.path.join(POSE_ASSETS_DIR, name), ctype)
            elif path == PREFIX + "/api/status":
                self._json(200, app.status())
            elif path == PREFIX + "/api/realtime/status":
                self._json(200, {"ok": True, "loaded": app.loaded,
                                 "realtime": app.realtime.status()})
            elif path == PREFIX + "/ws":
                app.proxy_websocket(self)
                return
            elif path.startswith(PREFIX + "/api/realtime/sessions/"):
                sid = path[len(PREFIX + "/api/realtime/sessions/"):].strip("/")
                snap = app.realtime.snapshot(sid)
                if snap is None:
                    self._json(404, {"error": {"code": "SESSION_UNKNOWN",
                                               "message": "sesión de runtime desconocida"}})
                else:
                    self._json(200, snap)
            elif path.startswith(PREFIX + "/api/cards/"):
                card_id = path[len(PREFIX + "/api/cards/"):].strip("/")
                if "/" in card_id or not card_id:
                    self._json(404, {"error": {"code": "NOT_FOUND", "message": "ruta no encontrada"}})
                else:
                    self._json(200, app.store.card(card_id))
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except LabError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": {"code": "INTERNAL", "message": f"{type(exc).__name__}: {exc}"}})

    def do_POST(self):
        app = self.server.labui
        path = self.path.split("?", 1)[0]
        try:
            body = self._read_body()
            if path.startswith(PREFIX + "/api/gates/") and path.endswith("/ready"):
                gate_id = path[len(PREFIX + "/api/gates/"):-len("/ready")].strip("/")
                revision = str(body.get("revision") or app.env()["revision"])
                checks = body.get("checks") or []
                if not isinstance(checks, list):
                    raise LabError("CHECKS_INVALID", "checks debe ser una lista", 400)
                ready = app.store.gate_ready(
                    gate_id, revision=revision, checks=checks,
                    notes=str(body.get("notes") or ""), actor=str(body.get("actor") or "opencode"),
                )
                self._json(200, {"ok": True, "ready": ready})
            elif path.startswith(PREFIX + "/api/gates/") and path.endswith("/renew"):
                gate_id = path[len(PREFIX + "/api/gates/"):-len("/renew")].strip("/")
                ready = app.store.renew_gate_ready(
                    gate_id,
                    revision=str(body.get("revision") or ""),
                    checks=body.get("checks") if isinstance(body.get("checks"), list) else [],
                    notes=str(body.get("notes") or ""),
                    actor=str(body.get("actor") or "opencode"),
                    fingerprint=str(body.get("fingerprint") or ""),
                    components=(body.get("components") if isinstance(body.get("components"), dict)
                                else None),
                    reason=str(body.get("reason") or ""),
                )
                self._json(200, {"ok": True, "ready": ready})
            elif path.startswith(PREFIX + "/api/realtime/sessions/") and path.endswith("/calibration"):
                sid = path[len(PREFIX + "/api/realtime/sessions/"):-len("/calibration")].strip("/")
                record = app.registry.get(sid)
                if record is None:
                    raise LabError("SESSION_UNKNOWN",
                                   "sesión de runtime desconocida para calibrar", 404)
                pairs = body.get("pairs")
                if not isinstance(pairs, list):
                    raise LabError("CALIBRATION_INVALID",
                                   "pairs debe ser una lista de pares [t_flash_ms, t_seen_ms]", 400)
                camera = record.get("camera") or {}
                profile = record.get("profile") or {}
                revision = str(record.get("revision") or "")
                try:
                    cal = make_screen_loopback_calibration(
                        pairs, camera=camera, profile=profile, revision=revision,
                        display_refresh_ms=body.get("display_refresh_ms"),
                        operator_reference=str(body.get("operator_reference") or ""))
                except (ValueError, TypeError) as exc:
                    raise LabError("CALIBRATION_INVALID", str(exc), 400)
                result = validate_physical_calibration(
                    cal, camera=camera, profile=profile, expected_revision=revision)
                metrics = record.get("metrics") or {}
                internal = {
                    "p50_ms": metrics.get("p50_ms"),
                    "p95_ms": metrics.get("p95_ms"),
                    "p99_ms": metrics.get("p99_ms"),
                    "input_fps": metrics.get("input_fps"),
                    "analyzed_fps": metrics.get("analyzed_fps"),
                    "samples": metrics.get("samples"),
                    "duration_s": metrics.get("duration_s", record.get("duration_s")),
                    "timing_known": bool(record.get("timing_known")),
                }
                app.store.record_calibration_attempt(
                    cal, camera=camera, profile=profile, revision=revision,
                    ok=bool(result["ok"]), reasons=list(result["reasons"]))
                if not result["ok"]:
                    # Rechazo de validacion fisica: HTTP 200 con evidencia medida
                    # para poder estudiar el fallo (p50/p95/p99 y metricas internas).
                    self._json(200, {
                        "ok": False,
                        "reasons": list(result["reasons"]),
                        "calibration": cal,
                        "validation": result,
                        "internal": internal,
                    })
                else:
                    app.store.record_calibration(
                        cal, camera=camera, profile=profile, revision=revision)
                    app.realtime.attach_physical_calibration(sid, cal)
                    self._json(200, {
                        "ok": True,
                        "reasons": [],
                        "calibration": cal,
                        "validation": result,
                        "internal": internal,
                    })
            elif path.startswith(PREFIX + "/api/realtime/sessions/") and path.endswith("/ticket"):
                sid = path[len(PREFIX + "/api/realtime/sessions/"):-len("/ticket")].strip("/")
                out = app.realtime.renew_ticket(sid)
                if out is None:
                    raise LabError("SESSION_EXPIRED",
                                   "lease/sesión de runtime expirada o desconocida", 404)
                self._json(200, {"ok": True, "transport": out})
            elif path.startswith(PREFIX + "/api/realtime/sessions/") and path.endswith("/heartbeat"):
                sid = path[len(PREFIX + "/api/realtime/sessions/"):-len("/heartbeat")].strip("/")
                out = app.realtime.heartbeat(sid)
                if out is None:
                    raise LabError("LEASE_EXPIRED", "lease expirada; recrear lease", 404)
                self._json(200, {"ok": True, "lease": out})
            elif path.startswith(PREFIX + "/api/realtime/sessions/") and path.endswith("/close"):
                # Cierre idempotente pensado para sendBeacon/pagehide (sin DELETE).
                sid = path[len(PREFIX + "/api/realtime/sessions/"):-len("/close")].strip("/")
                app.realtime.stop_session(sid)
                self._json(200, {"ok": True, "stopped": sid})
            elif path == PREFIX + "/api/realtime/sessions":
                try:
                    info = app.realtime.start_session(
                        camera=body.get("camera") if isinstance(body.get("camera"), dict) else {},
                        source=body.get("source") if isinstance(body.get("source"), dict) else {},
                        profile_id=str(body.get("profile") or "GENERAL_REALTIME"),
                        provider_kind=str(body.get("provider") or "auto"),
                    )
                except PermissionError as exc:
                    raise LabError("REALTIME_DISABLED", str(exc), 409)
                except ProviderNotAvailableError as exc:
                    raise LabError("PROVIDER_UNAVAILABLE", str(exc), 503)
                except RuntimeUnavailableError as exc:
                    raise LabError("RUNTIME_UNAVAILABLE", str(exc), 503)
                except ValueError as exc:
                    message = str(exc)
                    code = ("CAMERA_UNKNOWN" if message.startswith("instance_not_configured")
                            else "REALTIME_CONFIG_INVALID")
                    raise LabError(code, message, 400)
                self._json(200, {"ok": True, "session": info})
            elif path.startswith(PREFIX + "/api/cards/") and path.endswith("/attempts"):
                card_id = path[len(PREFIX + "/api/cards/"):-len("/attempts")].strip("/")
                attempt = app.store.record_attempt(
                    card_id, outcome=str(body.get("outcome") or ""),
                    summary=str(body.get("summary") or ""),
                    evidence=body.get("evidence") if isinstance(body.get("evidence"), list) else [],
                    notes=str(body.get("notes") or ""),
                    mode=str(body.get("mode") or "browser"),
                    camera=body.get("camera") if isinstance(body.get("camera"), dict) else None,
                    runtime_session_id=(str(body["runtime_session_id"])
                                        if body.get("runtime_session_id") else None),
                )
                self._json(200, {"ok": True, "attempt": attempt})
            elif path.startswith(PREFIX + "/api/cards/") and path.endswith("/decision"):
                card_id = path[len(PREFIX + "/api/cards/"):-len("/decision")].strip("/")
                decision = app.store.decide(
                    card_id, decision=str(body.get("decision") or ""),
                    note=str(body.get("note") or ""),
                    attempt_id=body.get("attempt_id") or None,
                )
                self._json(200, {"ok": True, "decision": decision})
            elif path.startswith(PREFIX + "/api/cards/") and path.endswith("/invalidate"):
                card_id = path[len(PREFIX + "/api/cards/"):-len("/invalidate")].strip("/")
                row = app.store.invalidate_card(card_id, reason=str(body.get("reason") or ""))
                self._json(200, {"ok": True, "invalidation": row})
            else:
                self._json(404, {"error": {"code": "NOT_FOUND", "message": "ruta no encontrada"}})
        except LabError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": {"code": "INTERNAL", "message": f"{type(exc).__name__}: {exc}"}})

    def do_DELETE(self):
        app = self.server.labui
        path = self.path.split("?", 1)[0]
        try:
            if path.startswith(PREFIX + "/api/realtime/sessions/"):
                sid = path[len(PREFIX + "/api/realtime/sessions/"):].strip("/")
                if app.realtime.stop_session(sid):
                    self._json(200, {"ok": True, "stopped": sid})
                else:
                    self._json(404, {"error": {"code": "SESSION_UNKNOWN",
                                               "message": "sesión de runtime desconocida"}})
            else:
                self._json(404, {"error": {"code": "NOT_FOUND", "message": "ruta no encontrada"}})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": {"code": "INTERNAL", "message": f"{type(exc).__name__}: {exc}"}})


class LabUiServer:
    """Servidor de la UI local. ``port=0`` usa puerto efímero (útil en pruebas)."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 8790, model: str | None = None,
                 camera: str = "0", profile: str = "labs/josvision/profiles/lab01.json",
                 out_root: str = OUT_ROOT_DEFAULT, repo_root: str | None = None,
                 duration_s: float = 10.0, realtime_enabled: bool | None = None,
                 mediapipe_model: str | None = None, runtime_url: str | None = None):
        if host != "127.0.0.1":
            raise ValueError("la UI de laboratorio solo puede escuchar en 127.0.0.1")
        if realtime_enabled is None:
            realtime_enabled = os.environ.get("JOSVISION_LABUI_REALTIME", "") == "1"
        if mediapipe_model is None:
            mediapipe_model = os.environ.get("JOSVISION_MEDIAPIPE_MODEL") or None
        if mediapipe_model is None:
            default_model = os.path.join(POSE_ASSETS_DIR, "pose_landmarker_lite.task")
            if os.path.isfile(default_model):
                mediapipe_model = default_model
        ctx = {
            "python": sys.executable,
            "repo_root": repo_root if repo_root is not None else find_repo_root(),
            "out_root": out_root,
            "model": model,
            "camera": camera,
            "profile": profile,
            "duration_s": duration_s,
            "realtime_enabled": bool(realtime_enabled),
            "mediapipe_model": mediapipe_model,
            # Servicio autonomo del runtime (solo loopback). La UI no aloja motor.
            "runtime_url": (runtime_url if runtime_url is not None
                            else os.environ.get("JOSVISION_RUNTIME_URL")
                            or "http://127.0.0.1:8795"),
        }
        self._httpd = ThreadingHTTPServer((host, int(port)), _Handler)
        self._httpd.daemon_threads = True
        self.host = self._httpd.server_address[0]
        self.port = self._httpd.server_address[1]
        self.url = f"http://{self.host}:{self.port}{PREFIX}"
        ctx["url"] = self.url
        self.ctx = ctx
        self.app = LabApp(ctx)
        self.store = self.app.store
        self._httpd.labui = self.app
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="jv-labui", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self):
        self._httpd.serve_forever()

    def stop(self):
        try:
            try:
                self.app.realtime.stop_all()
            except Exception:  # noqa: BLE001
                pass
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)


def build_server(**kwargs) -> LabUiServer:
    return LabUiServer(**kwargs)


def cmd_labui(args) -> int:
    try:
        srv = LabUiServer(host=args.host, port=args.port, model=args.model,
                          camera=args.camera, profile=args.profile,
                          out_root=args.out_root, repo_root=args.repo_root,
                          duration_s=args.duration_s)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    info = {"ok": True, "url": srv.url, "host": srv.host, "port": srv.port,
            "path": PREFIX, "model": srv.ctx.get("model"),
            "camera": srv.ctx.get("camera"), "out_root": srv.ctx.get("out_root"),
            "repo_root": srv.ctx.get("repo_root"),
            "nota": "solo 127.0.0.1; detener con Ctrl+C. Si miras desde otro equipo: ssh -L %d:127.0.0.1:%d <host>" % (srv.port, srv.port)}
    print(json.dumps(info, ensure_ascii=False), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0
