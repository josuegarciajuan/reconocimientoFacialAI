"""Servicio autonomo del runtime JosVision (opcional, activacion controlada).

Uso:
    python3 -m josvision_runtime.server --source-kind synthetic --fps 30 \
        --channel lab:engine --port 8795 [--provider simulated|mediapipe] \
        [--model /ruta/pose_landmarker_lite.task] [--profile GENERAL_REALTIME] \
        [--run-seconds 5] [--revision-file /var/lib/josvision-runtime/loaded-revision.json]

Expone:
    GET  /healthz   servicio vivo
    GET  /readyz    listo: proveedor disponible, fuente conectada, modelo cargado,
                    perfil satisfecho (HTTP 200/503 con motivo)
    GET  /status    estado del transporte y suscriptores
    WS   /ws?channel=<canal>&mode=video|observations&token=<hmac>

La marca de revision cargada solo se escribe DESPUES de que el motor arranque y
pase la primera comprobacion (un arranque fallido no queda como desplegado).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from typing import Optional

from .engine import EngineConfig, RealtimeEngine
from .inference import (
    MediaPipePoseProvider, SimulatedPoseProvider, build_provider,
)
from .profiles import get_profile
from .revision import RuntimeMarker, write_marker
from .sources import LocalClock, open_source
from .transport import TransportServer


def _build_source(kind: str, args, clock: LocalClock, scope: str, camera_id: str,
                  session_id: str):
    if kind == "synthetic":
        return open_source("synthetic", scope=scope, camera_id=camera_id, session_id=session_id,
                           fps=float(args.fps), width=int(args.width), height=int(args.height),
                           origin="known", clock=clock)
    if kind == "mjpeg_http":
        return open_source("mjpeg_http", scope=scope, camera_id=camera_id,
                           session_id=session_id, url=args.source_url, clock=clock)
    if kind == "snapshot":
        return open_source("snapshot", scope=scope, camera_id=camera_id,
                           session_id=session_id, url=args.source_url, clock=clock,
                           interval_s=float(args.snapshot_interval))
    if kind == "file_video":
        return open_source("file_video", scope=scope, camera_id=camera_id,
                           session_id=session_id, path=args.source_url, clock=clock,
                           realtime=not args.fast_file)
    if kind in ("rtsp", "rtsp_ffmpeg"):
        return open_source("rtsp_ffmpeg", scope=scope, camera_id=camera_id,
                           session_id=session_id, url=args.source_url, clock=clock)
    raise SystemExit(f"tipo de fuente desconocido: {kind}")


def _build_provider(args):
    if args.provider == "simulated":
        return SimulatedPoseProvider(delay_ms=float(args.simulated_delay_ms))
    if args.provider == "mediapipe":
        return MediaPipePoseProvider(model_path=args.model)
    return build_provider(args.provider)


def _ready_detail(engine: RealtimeEngine, args) -> dict:
    info = engine.provider.info()
    src = engine.source.status()
    verdict = engine.status().get("verdict") or {}
    model_loaded = bool(info.available)
    source_connected = src.get("state") == "streaming" or src.get("state") == "stopped"
    profile_ok = bool(verdict.get("satisfied"))
    reasons = []
    if not info.available:
        reasons.append("provider_unavailable")
    if not source_connected:
        reasons.append("source_not_connected")
    if args.provider == "mediapipe" and not model_loaded:
        reasons.append("model_not_loaded")
    if not profile_ok:
        reasons.append("profile_not_satisfied")
    if args.require_profile and not profile_ok:
        reasons.append("profile_required")
    ready = not reasons
    return {
        "ready": ready, "reasons": reasons,
        "service_active": True,
        "provider_available": bool(info.available),
        "provider_name": info.name, "provider_is_real": info.is_real,
        "model_loaded": model_loaded, "model_hash": info.model_hash,
        "source_connected": source_connected, "source_state": src.get("state"),
        "profile_satisfied": profile_ok, "profile_id": verdict.get("profile_id"),
        "profile_version": verdict.get("profile_version"),
        "revision": engine.config.revision,
    }


def build_engine(args) -> tuple[RealtimeEngine, TransportServer]:
    clock = LocalClock()
    scope = args.scope
    session_id = args.session_id or f"srv-{os.getpid()}"
    source = _build_source(args.source_kind, args, clock, scope, args.camera_id, session_id)
    provider = _build_provider(args)
    profile = get_profile(args.profile)
    config = EngineConfig(scope=scope, session_id=session_id, profile=profile,
                          workers=int(args.workers), provider_key=args.provider,
                          channel=args.channel, revision=args.revision or "")
    holder: dict = {}

    def health():
        eng = holder.get("engine")
        if eng is None:
            return {"ready": False, "reason": "engine_not_started"}
        return _ready_detail(eng, args)

    transport = TransportServer(host="127.0.0.1", port=int(args.port), secret=args.secret,
                                health_provider=health)
    engine = RealtimeEngine(source, provider, config=config, transport=transport, clock=clock)
    holder["engine"] = engine
    return engine, transport


def main(argv: Optional[list] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--manager" in raw:
        from .manager import main as manager_main
        return manager_main([a for a in raw if a != "--manager"])
    ap = argparse.ArgumentParser(description="JosVision Realtime Engine (servicio autonomo)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8795)
    ap.add_argument("--channel", default="lab:engine")
    ap.add_argument("--scope", default="lab")
    ap.add_argument("--camera-id", default="engine0")
    ap.add_argument("--session-id", default="")
    ap.add_argument("--source-kind", default="synthetic",
                    choices=("synthetic", "mjpeg_http", "snapshot", "file_video", "rtsp_ffmpeg"))
    ap.add_argument("--source-url", default="")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--width", type=int, default=320)
    ap.add_argument("--height", type=int, default=240)
    ap.add_argument("--snapshot-interval", type=float, default=0.2)
    ap.add_argument("--fast-file", action="store_true")
    ap.add_argument("--profile", default="DIAGNOSTIC")
    ap.add_argument("--provider", default="simulated")
    ap.add_argument("--model", default=None)
    ap.add_argument("--simulated-delay-ms", type=float, default=0.0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--secret", default=os.environ.get("JOSVISION_RUNTIME_TOKEN", ""))
    ap.add_argument("--revision", default="")
    ap.add_argument("--revision-file",
                    default=os.environ.get("JOSVISION_RUNTIME_REVISION_FILE", ""))
    ap.add_argument("--require-profile", action="store_true")
    ap.add_argument("--run-seconds", type=float, default=0.0,
                    help="0 = hasta SIGTERM (util para humo con duracion acotada)")
    args = ap.parse_args(argv)

    if args.host != "127.0.0.1":
        print(json.dumps({"ok": False, "error": "solo loopback"}), file=sys.stderr)
        return 2

    try:
        engine, transport = build_engine(args)
    except Exception as exc:  # noqa: BLE001
        # Arranque fallido: NO se escribe la marca de despliegue correcto.
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
              file=sys.stderr)
        return 1

    try:
        transport.start()
        engine.start()
    except Exception as exc:  # noqa: BLE001
        try:
            engine.close()
            transport.stop()
        except Exception:  # noqa: BLE001
            pass
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}),
              file=sys.stderr)
        return 1

    # Marca de revision cargada: solo tras arrancar correctamente.
    rev = {"ok": True, "port": transport.port, "channel": args.channel,
           "provider": engine.provider.info().name,
           "provider_is_real": engine.provider.info().is_real,
           "profile": args.profile, "revision": args.revision,
           "revision_file": args.revision_file}
    if args.revision_file:
        marker = RuntimeMarker.capture(os.getcwd(), ["packages/josvision-runtime/src/josvision_runtime"],
                                       component="josvision-runtime")
        write_marker(args.revision_file, {**marker.as_dict(), "config": {
            "source_kind": args.source_kind, "profile": args.profile,
            "provider": args.provider, "port": transport.port}})
    print(json.dumps(rev, ensure_ascii=False), flush=True)

    stop = {"flag": False}

    def _sig(_signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    started = time.time()
    try:
        while not stop["flag"]:
            time.sleep(0.1)
            if args.run_seconds and time.time() - started >= args.run_seconds:
                break
    finally:
        try:
            engine.close()
        finally:
            transport.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
