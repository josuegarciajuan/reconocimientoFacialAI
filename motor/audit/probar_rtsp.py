#!/usr/bin/env python3
"""Sonda RTSP controlada por cámara (SOLO LECTURA, sin tocar la cámara).

Mide transporte/perfil de UNA cámara de forma temporal y con límites duros:

- La URL se carga **por id** desde la BD (``ws.php listado_camaras_bench``) y
  NUNCA aparece en argv, logs, JSON ni excepciones: pasar la URL por argumento
  la dejaría visible en ``ps``.
- Un lock de fichero impide dos sondas simultáneas (dos lectores del mismo
  stream pueden confundir la medición y sobrecargar la cámara).
- ``--metadata-only`` abre y lee un frame para reportar resolución/códec/fps
  anunciados y el tiempo de apertura; ``--decode`` decodifica N segundos con la
  misma ``LatestFrameCapture`` del pipeline (último frame, TCP/UDP, un hilo).

Uso:
    python3 -m motor.audit.probar_rtsp --cam 17 --segundos 15
    python3 -m motor.audit.probar_rtsp --cam 17 --transport udp --decode
    python3 -m motor.audit.probar_rtsp --cam 17 --metadata-only --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import re
import sys
import time

_LOCK_PATH = os.path.join("motor", "logs", ".probar_rtsp.lock")


def _cargar_herramienta_dahua():
    ruta = pathlib.Path(__file__).resolve().parents[2] / "tools" / "camaras_dahua.py"
    if not ruta.is_file():
        return None
    spec = importlib.util.spec_from_file_location("camaras_dahua_tool", ruta)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001
        return None
    return mod


def cargar_url(camera_id: str, ruta: str = ".") -> str:
    """URL RTSP de la cámara (nunca se imprime). ``""`` si no existe."""
    tool = _cargar_herramienta_dahua()
    if tool is None:
        return ""
    try:
        for cam in tool.load_camaras_ws(os.path.abspath(ruta)):
            if str(cam.get("cam")) == str(camera_id):
                return str(cam.get("url") or "")
    except Exception:  # noqa: BLE001 — sin BD no hay sonda posible
        return ""
    return ""


def _lock():
    """Lock exclusivo best-effort; devuelve el objeto o ``None`` si ocupado."""
    try:
        from filelock import FileLock, Timeout

        os.makedirs(os.path.dirname(_LOCK_PATH) or ".", exist_ok=True)
        candado = FileLock(_LOCK_PATH, timeout=0.1)
        try:
            candado.acquire()
            return candado
        except Timeout:
            return None
    except ImportError:  # pragma: no cover — sin filelock se sigue sin lock
        return object()


def _liberar(candado) -> None:
    try:
        candado.release()
    except Exception:  # noqa: BLE001
        pass


def _percentil(valores: list[float], p: float):
    if not valores:
        return None
    vals = sorted(valores)
    k = max(0, min(len(vals) - 1, int(round((len(vals) - 1) * p))))
    return round(vals[k], 3)


def sondear_metadata(url: str, *, transport: str = "tcp",
                     open_timeout_ms: int = 5000,
                     read_timeout_ms: int = 5000,
                     n_threads: int = 1, opener=None) -> dict:
    """Abre, lee UN frame y reporta metadatos y latencias (sin decodificar más)."""
    from motor.core.stream_capture import _default_opener, _probe_metadata

    abridor = opener or (lambda u, om, rm: _default_opener(u, om, rm, n_threads))
    t0 = time.monotonic()
    out: dict = {"transport": transport}
    cap = None
    try:
        cap = abridor(url, open_timeout_ms, read_timeout_ms)
        abierto = bool(getattr(cap, "isOpened", lambda: True)())
        out["open_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        out["abierto"] = abierto
        if not abierto:
            return out
        t1 = time.monotonic()
        ok, frame = cap.read()
        out["first_frame_ms"] = round((time.monotonic() - t1) * 1000.0, 1)
        out["primer_frame"] = bool(ok)
        if ok and frame is not None:
            out["shape"] = list(getattr(frame, "shape", ()) or ())
        out.update(_probe_metadata(cap))
        return out
    except Exception as exc:  # noqa: BLE001 — la sonda informa, no revienta
        from motor.stream_camera_worker import sanitize_error

        out["error"] = sanitize_error(exc)
        return out
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass


def sondear_decode(url: str, *, segundos: float = 15.0, transport: str = "tcp",
                   n_threads: int = 1, opener=None) -> dict:
    """Decodifica ``segundos`` con la captura real y resume FPS/huecos/errores."""
    from motor.core.stream_capture import LatestFrameCapture
    from motor.stream_capture_metrics import CaptureMetrics

    metrics = CaptureMetrics(backend="thread", transport=transport,
                             decoder_threads=n_threads)
    cap = LatestFrameCapture(
        url, rtsp_transport=transport, n_threads=n_threads, metrics=metrics,
        opener=opener, backoff_s=0.2, backoff_max_s=1.0,
        backoff_jitter=0.0, name="probar-rtsp")
    gaps: list[float] = []
    frames = 0
    primer_ts = None
    ultimo_ts = None
    t0 = time.monotonic()
    cpu0 = time.process_time()
    try:
        while (time.monotonic() - t0) < max(0.5, float(segundos)):
            ok, _frame, ts, _dropped = cap.read_latest(0.2)
            if not ok:
                continue
            frames += 1
            if primer_ts is None:
                primer_ts = ts
            elif ultimo_ts is not None:
                gaps.append(max(0.0, float(ts) - float(ultimo_ts)))
            ultimo_ts = ts
    finally:
        cap.stop()
    duracion = max(1e-6, time.monotonic() - t0)
    stats = cap.stats()
    return {
        "transport": transport,
        "segundos": round(duracion, 2),
        "frames": frames,
        "fps": round(frames / duracion, 2),
        "decoded_fps_60s": stats.get("decoded_fps_60s"),
        "gap_p50_s": _percentil(gaps, 0.5),
        "gap_p95_s": _percentil(gaps, 0.95),
        "gap_max_s": round(max(gaps), 3) if gaps else None,
        "reconnects": stats.get("reconnects"),
        "reconnect_reasons": stats.get("reconnect_reasons") or {},
        "errors_by_category": stats.get("errors_by_category") or {},
        "codec": stats.get("codec") or "",
        "width": stats.get("width"),
        "height": stats.get("height"),
        "source_fps": stats.get("source_fps"),
        "cpu_s": round(time.process_time() - cpu0, 3),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cam", required=True, help="id de cámara (la URL sale de la BD)")
    ap.add_argument("--ruta", default=".", help="raíz del proyecto")
    ap.add_argument("--segundos", type=float, default=15.0)
    ap.add_argument("--transport", choices=("tcp", "udp"), default="tcp")
    ap.add_argument("--decode-threads", type=int, default=1)
    ap.add_argument("--profile", choices=("sub", "main"), default="sub",
                    help="perfil RTSP a sondear: substream (defecto) o main "
                         "(piloto de captura de alta resolución; nunca imprime URL)")
    modo = ap.add_mutually_exclusive_group()
    modo.add_argument("--metadata-only", action="store_true",
                      help="solo apertura + un frame (por defecto)")
    modo.add_argument("--decode", action="store_true",
                      help="decodificar durante --segundos")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    candado = _lock()
    if candado is None:
        print("error: ya hay una sonda RTSP en curso", file=sys.stderr)
        return 3
    try:
        url = cargar_url(args.cam, args.ruta)
        if not url:
            print(f"error: cámara {args.cam} sin URL RTSP en la BD", file=sys.stderr)
            return 2
        if args.profile == "main":
            # Piloto de alta resolución: mismo host/credenciales, stream principal.
            from motor.core.hq_capture import main_url

            url = main_url(url)
        else:
            # V4.2/Q03: --profile sub fuerza el substream (subtype=1 /
            # streamType=sub) cuando la URL lo declara.
            from motor.core.hq_capture import substream_url

            sub, _motivo = substream_url(url)
            if sub:
                url = sub
        if args.decode:
            res = sondear_decode(url, segundos=args.segundos,
                                 transport=args.transport,
                                 n_threads=args.decode_threads)
        else:
            res = sondear_metadata(url, transport=args.transport,
                                   n_threads=args.decode_threads)
        res["camera_id"] = str(args.cam)
        res["profile"] = args.profile
    finally:
        _liberar(candado)

    texto = json.dumps(res, ensure_ascii=False, indent=2) if args.json else \
        "\n".join(f"{k}: {v}" for k, v in res.items())
    assert "rtsp://" not in texto  # defensa: nunca debe filtrarse la URL
    print(texto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
