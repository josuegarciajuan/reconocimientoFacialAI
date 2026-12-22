#!/usr/bin/env python3
"""V4.11 — Consulta del recorrido de pases históricos por cámara/tiempo.

Lee `motor/logs/stream_status.json` (solo lectura) y muestra la trazabilidad
de cada pase: admisión, ventana (completa/parcial), frames, caras, asociación,
candidato y ACK, con el motivo exacto de cada pérdida.
"""
from __future__ import annotations

import argparse
import json
import sys


def consultar(status_path: str, camera: str | None = None,
              since: float | None = None) -> list:
    with open(status_path, encoding="utf-8") as fh:
        data = json.load(fh)
    hq = data.get("hq_history") or {}
    rows = hq.get("pass_trace") or []
    out = []
    for r in rows:
        if camera is not None and str(r.get("camera_id")) != str(camera):
            continue
        if since is not None and float(r.get("received_at") or 0.0) < float(
                since):
            continue
        out.append(r)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Consulta el recorrido de pases históricos (RF V4.11)")
    ap.add_argument("--status", default="motor/logs/stream_status.json")
    ap.add_argument("--camera", default=None)
    ap.add_argument("--since", type=float, default=None,
                    help="timestamp epoch mínimo de recepción del pase")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        rows = consultar(args.status, camera=args.camera, since=args.since)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error leyendo estado: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("Sin pases trazados para el filtro.")
        return 0
    for r in rows:
        print(
            f"{time_str(r.get('received_at'))} cam={r.get('camera_id')} "
            f"pass={r.get('request_id')} outcome={r.get('outcome')} "
            f"cobertura={r.get('coverage')}"
            f"({r.get('coverage_reason') or '-'}) "
            f"frames={r.get('frames_decoded')} caras={r.get('frames_face')} "
            f"asoc={r.get('faces_associated')} candidato="
            f"{r.get('candidate_delivered')} ack={r.get('ack')} "
            f"motivo={r.get('motivo') or '-'}")
    return 0


def time_str(ts) -> str:
    try:
        import datetime
        return datetime.datetime.fromtimestamp(float(ts)).strftime(
            "%H:%M:%S")
    except Exception:  # noqa: BLE001
        return "-"


if __name__ == "__main__":
    sys.exit(main())
