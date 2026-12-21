"""Gestor de sesiones autonomo del runtime (servicio rf-josvision-runtime).

Un unico proceso atiende VARIAS sesiones de camara creadas dinamicamente (no
una camara fija por proceso). Arranca SIN abrir camaras: solo crea sesiones
cuando se piden por la API loopback. Estados independientes y honestos:

* service_active       - el proceso responde
* provider_real_available - el proveedor real puede usarse (dependencias)
* model_configured / model_present / model_hash_ok / model_loaded
* source_connected     - por sesion (una fuente stopped no es vigente)

API loopback (solo 127.0.0.1):
  GET  /healthz            servicio vivo
  GET  /readyz             listo para aceptar sesiones con proveedor real
  GET  /status             estados + sesiones + catalogo de camaras (sin URLs)
  POST /sessions           {camera:{source,instance,id,name}, profile, provider}
  GET  /sessions/<id>      resumen de la sesion
  DELETE /sessions/<id>    cerrar sesion
El WebSocket JVR1 de cada sesion lo sirve el ``TransportServer`` interno; la
respuesta de creacion incluye puerto/canal/token HMAC de esa sesion.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .cameras import CameraResolver, CameraSourceError
from .engine import EngineConfig, RealtimeEngine
from .inference import (
    POSE_LANDMARKER_LITE_SHA256, ProviderUnavailableError, SimulatedPoseProvider,
    build_provider, provider_catalog,
)
from .profiles import DEFAULT_PROFILES, get_profile, profile_summary
from .revision import RuntimeMarker, write_marker
from .sources import LocalClock, open_source
from .transport import TransportServer, make_token


class ProviderRequiredError(RuntimeError):
    code = "provider_unavailable"


def model_state(path: Optional[str]) -> dict:
    if not path:
        return {"configured": False, "present": False, "hash_ok": False, "sha256": None}
    present = os.path.isfile(path)
    digest = None
    hash_ok = False
    if present:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        digest = h.hexdigest()
        hash_ok = digest == POSE_LANDMARKER_LITE_SHA256
    return {"configured": True, "present": present, "hash_ok": hash_ok, "sha256": digest}


class SessionManager:
    def __init__(self, *, model_path: Optional[str], revision: str = "",
                 transport_secret: Optional[str] = None,
                 resolver: Optional[CameraResolver] = None,
                 revision_marker: Optional[dict] = None):
        self.model_path = model_path
        self.revision_marker = revision_marker or {}
        # La revision anunciada es la CARGADA al arrancar (capturada una vez), no
        # una lectura dinamica de Git por peticion.
        self.revision = str(revision or self.revision_marker.get("revision") or "")
        self.resolver = resolver or CameraResolver.from_env()
        shared_key = transport_secret if transport_secret is not None else (
            os.environ.get("JOSVISION_RUNTIME_TOKEN", "") or uuid.uuid4().hex)
        self._signing_key = shared_key
        self.transport = TransportServer(host="127.0.0.1", port=0, secret=shared_key,
                                         health_provider=self.readiness)
        self.transport.start()
        self._lock = threading.RLock()
        self._sessions: dict[str, dict] = {}
        self._started_at = time.time()

    # -- estado --------------------------------------------------------------
    def providers(self) -> list[dict]:
        return provider_catalog(model_path=None, mediapipe_model_path=self.model_path)

    def provider_real_available(self) -> bool:
        return any(p.get("name") == "mediapipe-pose-server" and p.get("available")
                   for p in self.providers())

    def model_loaded(self) -> bool:
        try:
            prov = build_provider("mediapipe", model_path=self.model_path)
            info = prov.info()
            try:
                prov.close()
            except Exception:  # noqa: BLE001
                pass
            return bool(info.available)
        except Exception:  # noqa: BLE001
            return False

    def readiness(self) -> dict:
        model = model_state(self.model_path)
        real_ok = self.provider_real_available()
        loaded = self.model_loaded() if real_ok else False
        reasons = []
        if not real_ok:
            reasons.append("provider_real_unavailable")
        if not model.get("present"):
            reasons.append("model_missing")
        elif not model.get("hash_ok"):
            reasons.append("model_hash_mismatch")
        if not loaded:
            reasons.append("model_not_loaded")
        return {
            "service_active": True,
            "ready": not reasons,
            "reasons": reasons,
            "provider_real_available": real_ok,
            "model_configured": model["configured"],
            "model_present": model["present"],
            "model_hash_ok": model["hash_ok"],
            "model_sha256": model["sha256"],
            "model_loaded": loaded,
            "revision": self.revision,
            "fingerprint": self.revision_marker.get("fingerprint"),
            "cameras_configured": bool(self.resolver.configured()),
        }

    def status(self) -> dict:
        with self._lock:
            sessions = [{
                "session_id": sid, "camera": info["camera"], "profile_id": info["profile_id"],
                "provider": info["provider"].get("name"), "provider_real": bool(info["provider"].get("is_real")),
                "source_kind": info["source_kind"], "source_real": info["source_real"],
                "source_state": self._source_state(info),
                "channel": info["channel"], "closed": bool(info.get("closed")),
            } for sid, info in self._sessions.items()]
        return {
            "schema": "josvision.runtime-service/1",
            "readiness": self.readiness(),
            "camera_sources": self.resolver.sources(),
            "providers": self.providers(),
            "profiles": [profile_summary(p) for p in DEFAULT_PROFILES.values()],
            "transport": {"connections": self.transport.status()["connections"],
                          "port": self.transport.port},
            "sessions": sessions,
        }

    @staticmethod
    def _source_state(entry: dict) -> str:
        try:
            return str(entry["source"].status().get("state") or "")
        except Exception:  # noqa: BLE001
            return ""

    # -- sesiones ------------------------------------------------------------
    def start_session(self, body: dict) -> dict:
        camera = body.get("camera") if isinstance(body.get("camera"), dict) else {}
        source_req = body.get("source") if isinstance(body.get("source"), dict) else {}
        profile_id = str(body.get("profile") or "GENERAL_REALTIME")
        provider_kind = str(body.get("provider") or "auto").strip().lower()
        diagnostic = bool(body.get("diagnostic"))

        scope = str(camera.get("source") or "lab")
        camera_id = str(camera.get("id") or "")
        if not camera_id:
            raise ValueError("camera_incomplete: falta id")
        session_id = "rts-" + uuid.uuid4().hex[:12]
        clock = LocalClock()

        if source_req.get("kind") == "synthetic":
            if not diagnostic:
                raise ValueError("synthetic_requires_diagnostic: el banco sintetico exige diagnostic=true")
            src = open_source("synthetic", scope=scope, camera_id=camera_id, session_id=session_id,
                              fps=float(source_req.get("fps") or 30), width=320, height=240,
                              origin="known", clock=clock)
            source_real = False
            source_kind = "synthetic"
        else:
            resolved = self.resolver.resolve(camera)
            src = open_source("mjpeg_http", scope=scope, camera_id=camera_id,
                              session_id=session_id, url=resolved["url"], clock=clock)
            source_real = True
            source_kind = "mjpeg_http"

        if provider_kind in ("simulated", "simulated-pose"):
            if not diagnostic:
                raise ValueError("simulated_requires_diagnostic: el proveedor simulado exige diagnostic=true")
            prov = SimulatedPoseProvider()
            provider_info = prov.info().as_dict()
        else:
            if provider_kind not in ("auto", "real", "mediapipe"):
                raise ValueError(f"proveedor desconocido: {provider_kind!r}")
            prov = build_provider("mediapipe", model_path=self.model_path)
            provider_info = prov.info().as_dict()
            if not prov.info().available:
                raise ProviderRequiredError(
                    f"mediapipe-pose-server: {prov.info().unavailable_reason or 'no disponible'}")

        profile = get_profile(profile_id)
        channel = f"{scope}:{camera_id}:{session_id}"
        config = EngineConfig(scope=scope, session_id=session_id, profile=profile, workers=1,
                              provider_key=provider_info.get("name", "provider"),
                              channel=channel, revision=self.revision)
        engine = RealtimeEngine(src, prov, config=config, clock=clock,
                                transport=self.transport,
                                revision_marker=self.revision_marker)
        engine.start()
        info = {
            "session_id": session_id, "camera": camera, "scope": scope,
            "source_kind": source_kind, "source_real": source_real,
            "provider": provider_info, "profile_id": profile["id"],
            "profile_version": profile["version"], "channel": channel,
            "started_at_s": time.time(), "closed": False,
            "engine": engine, "source": src, "clock": clock, "revision": self.revision,
        }
        with self._lock:
            self._sessions[session_id] = info
        client_ticket = make_token(self._signing_key, channel, time.time())
        return {
            "session_id": session_id, "scope": scope, "source_kind": source_kind,
            "source_real": source_real, "profile_id": profile["id"],
            "profile_version": profile["version"], "provider": provider_info,
            "transport": {"path": "/ws", "port": self.transport.port, "channel": channel,
                          "ticket": client_ticket, "mode": "video", "protocol": "JVR1"},
        }

    def summary(self, session_id: str) -> Optional[dict]:
        with self._lock:
            entry = self._sessions.get(session_id)
        if entry is None:
            return None
        engine = entry["engine"]
        st = engine.status()
        proc = st.get("processing") or {}
        lat = (st.get("latency") or {}).get("internal") or {}
        metrics = {
            "samples": lat.get("n"), "p50_ms": lat.get("p50"), "p95_ms": lat.get("p95"),
            "p99_ms": lat.get("p99"), "input_fps": proc.get("input_fps"),
            "analyzed_fps": proc.get("perception_fps"),
            "profile_satisfied": bool((st.get("verdict") or {}).get("satisfied")),
            "source_state": self._source_state(entry),
            "source_connected": self._source_state(entry) in ("streaming", "connected", "running"),
            "duration_s": round(time.time() - float(entry.get("started_at_s") or time.time()), 2),
            "counters": proc.get("counters"),
        }
        return {
            "session_id": session_id, "camera": entry["camera"],
            "source_kind": entry["source_kind"], "source_real": entry["source_real"],
            "provider": proc.get("provider") or entry["provider"],
            "profile": st.get("profile") or {"id": entry["profile_id"],
                                             "version": entry["profile_version"]},
            "revision": entry.get("revision"),
            "metrics": metrics,
            "diagnostics": st.get("diagnostics"),
            "coverage_state": (st.get("coverage") or {}).get("state"),
            "timing_known": (st.get("source") or {}).get("timing_known"),
            "closed": bool(entry.get("closed")),
            "source_status": st.get("source"),
            "verdict": st.get("verdict"),
        }

    def stop_session(self, session_id: str) -> bool:
        with self._lock:
            entry = self._sessions.get(session_id)
            if entry is None:
                return False
            entry["closed"] = True
            engine = entry.get("engine")
        try:
            engine.close()
        except Exception:  # noqa: BLE001
            pass
        return True

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._sessions)
        for sid in ids:
            self.stop_session(sid)
        self.transport.stop()

    # -- HTTP ----------------------------------------------------------------
    def make_http(self, host: str = "127.0.0.1", port: int = 8795) -> "ThreadingHTTPServer":
        manager = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def _json(self, code: int, obj: dict):
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return {}
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    obj = json.loads(raw.decode("utf-8") or "{}")
                    return obj if isinstance(obj, dict) else {}
                except Exception:  # noqa: BLE001
                    return {}

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    self._json(200, {"ok": True, "service_active": True})
                elif path == "/readyz":
                    r = manager.readiness()
                    self._json(200 if r["ready"] else 503, r)
                elif path == "/status":
                    self._json(200, manager.status())
                elif path.startswith("/sessions/"):
                    sid = path[len("/sessions/"):].strip("/")
                    s = manager.summary(sid)
                    if s is None:
                        self._json(404, {"error": {"code": "SESSION_UNKNOWN"}})
                    else:
                        self._json(200, s)
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                if path == "/sessions":
                    try:
                        out = manager.start_session(self._body())
                    except CameraSourceError as exc:
                        self._json(400, {"error": {"code": exc.code, "message": exc.message}})
                    except ProviderRequiredError as exc:
                        self._json(503, {"error": {"code": exc.code, "message": str(exc)}})
                    except ValueError as exc:
                        self._json(400, {"error": {"code": "CONFIG_INVALID", "message": str(exc)}})
                    except Exception as exc:  # noqa: BLE001
                        self._json(500, {"error": {"code": "INTERNAL",
                                                   "message": f"{type(exc).__name__}: {exc}"}})
                    else:
                        self._json(200, {"ok": True, "session": out})
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

            def do_DELETE(self):
                path = self.path.split("?", 1)[0]
                if path.startswith("/sessions/"):
                    sid = path[len("/sessions/"):].strip("/")
                    if manager.stop_session(sid):
                        self._json(200, {"ok": True, "stopped": sid})
                    else:
                        self._json(404, {"error": {"code": "SESSION_UNKNOWN"}})
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

        srv = ThreadingHTTPServer((host, int(port)), H)
        srv.daemon_threads = True
        return srv


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Servicio gestor de sesiones JosVision Runtime")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8795)
    ap.add_argument("--model", default=os.environ.get("JOSVISION_MEDIAPIPE_MODEL") or None)
    ap.add_argument("--revision", default=os.environ.get("JOSVISION_RUNTIME_REVISION", ""))
    ap.add_argument("--revision-file", default=os.environ.get("JOSVISION_RUNTIME_REVISION_FILE", ""))
    ap.add_argument("--run-seconds", type=float, default=0.0)
    args = ap.parse_args(argv)
    if args.host != "127.0.0.1":
        print(json.dumps({"ok": False, "error": "solo loopback"}), file=sys.stderr)
        return 2

    marker = {}
    try:
        marker = RuntimeMarker.capture(os.getcwd(), ["packages/josvision-runtime/src/josvision_runtime"],
                                       component="josvision-runtime").as_dict()
    except Exception:  # noqa: BLE001
        marker = {}
    manager = SessionManager(model_path=args.model, revision=args.revision,
                             revision_marker=marker)
    httpd = manager.make_http("127.0.0.1", args.port)
    ready = manager.readiness()
    if args.revision_file and ready["ready"]:
        write_marker(args.revision_file, {**marker, "config": {
            "model": args.model, "port": args.port, "mode": "manager"}})
    print(json.dumps({"ok": True, "service": "rf-josvision-runtime", "port": args.port,
                      "readiness": ready, "revision": args.revision}, ensure_ascii=False),
          flush=True)

    stop = {"flag": False}

    def _sig(_s, _f):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    started = time.time()
    try:
        while not stop["flag"]:
            time.sleep(0.1)
            if args.run_seconds and time.time() - started >= args.run_seconds:
                break
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        manager.stop_all()
    return 0
