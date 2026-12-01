#!/usr/bin/env python3
"""Grabación del banco de pruebas desde las cámaras — stream_bench/build_bench.py

Graba clips con `ffmpeg -c copy` (sin recodificar: no consume CPU de x264 y el clip es
exactamente lo que ve el motor) directamente de la cámara RTSP o de la URL de prueba.
NUNCA toca la cola del detector ni el directorio `motor/videos/`: todo va a
`motor/sandbox_stream/banco/` (gitignored).

El listado de cámaras sale de la BD de la casa (`ws.php listado_camaras` si está
disponible) o de un fichero JSON con `[{ "cam", "url", "etiqueta" }]` que se pasa con
`--camaras`. Credenciales: en `.env` / en la URL; nunca se escriben en el manifest.

Uso:

    # Grabar 10 min de dos cámaras y construir el manifest
    motor/venv/bin/python -m motor.scripts.stream_bench.build_bench \
        --camaras camaras_bench.json --minutes 10 --out motor/sandbox_stream/banco

    # Sin fichero: usa ws.php (requiere la app y la BD disponibles)
    motor/venv/bin/python -m motor.scripts.stream_bench.build_bench --minutes 5
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))


def _ws(*args) -> str:
    """Lee datos de la casa vía `ws.php`; silencioso si la app no está disponible."""
    try:
        r = subprocess.run(["php", os.path.join(PROYECTO, "ws.php"), *map(str, args)],
                           capture_output=True, text=True, timeout=20, cwd=PROYECTO)
        return r.stdout.strip()
    except Exception:
        return ""


def camaras_desde_casa() -> list[dict]:
    """Cámaras activas con URL de conexión (si `ws.php` las expone)."""
    raw = _ws("listado_camaras_bench")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for c in data if isinstance(data, list) else data.get("camaras", []):
        url = c.get("url_conexion") or c.get("url")
        if url:
            out.append({"cam": str(c.get("id") or c.get("camara_id")), "url": url,
                        "etiqueta": c.get("nombre") or ""})
    return out


def load_camaras(path: str | None) -> list[dict]:
    if path:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data["camaras"] if isinstance(data, dict) else data
    return camaras_desde_casa()


def grabar(url: str, destino: str, seconds: int, extra: list[str] | None = None) -> bool:
    """Graba `seconds` segundos con copia de flujo (sin recodificar)."""
    # `-fflags +genpts`: algunas cámaras (HEVC con audio PCM alaw) entregan paquetes sin
    # timestamp y el muxer falla al copiar; `-an` evita el audio (no se usa) y `hvc1`
    # permite HEVC dentro de MP4. Sin recodificar: mismo pixel que ve el motor.
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-rtsp_transport", "tcp", "-fflags", "+genpts", "-i", url,
           "-t", str(seconds), "-an", "-c:v", "copy", "-tag:v", "hvc1",
           "-movflags", "+faststart", "-f", "mp4", destino]
    if extra:
        cmd[-1:-1] = extra
    t0 = time.time()
    try:
        r = subprocess.run(cmd, timeout=seconds + 60, capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        print(f"  timeout grabando {destino}")
        return False
    if r.returncode != 0:
        print(f"  ffmpeg falló ({r.returncode}): {r.stderr.strip()[:300]}")
        return False
    size = os.path.getsize(destino) if os.path.exists(destino) else 0
    print(f"  {os.path.basename(destino)}  {size/1e6:.1f} MB  {time.time()-t0:.1f}s")
    return size > 10_000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--camaras", default=None, help="JSON [{cam,url,etiqueta}]")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--segment-minutes", type=float, default=5.0)
    ap.add_argument("--out", default=os.path.join(PROYECTO, "motor/sandbox_stream/banco"))
    ap.add_argument("--fps", type=int, default=0, help="0 = mantener fps de la cámara")
    args = ap.parse_args()

    camaras = load_camaras(args.camaras)
    if not camaras:
        print("No hay cámaras: pasa --camaras con un JSON [{cam,url,etiqueta}] "
              "o expón `listado_camaras_bench` en ws.php.")
        return 2

    os.makedirs(args.out, exist_ok=True)
    manifest_path = os.path.join(args.out, "manifest.json")
    manifest = {"created_at": datetime.now().isoformat(timespec="seconds"),
                "source": args.camaras or "ws.php",
                "clips": []}
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, encoding="utf-8") as fh:
                prev = json.load(fh)
            manifest["clips"] = prev.get("clips", [])
        except json.JSONDecodeError:
            pass

    seg_s = max(30, int(args.segment_minutes * 60))
    total_s = max(seg_s, int(args.minutes * 60))
    n_seg = max(1, total_s // seg_s)

    for cam in camaras:
        cam_id = str(cam["cam"])
        cam_dir = os.path.join(args.out, cam_id)
        os.makedirs(cam_dir, exist_ok=True)
        for k in range(n_seg):
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            name = f"{cam_id}_{stamp}_s{k + 1}.mp4"
            path = os.path.join(cam_dir, name)
            print(f"cam {cam_id} segmento {k + 1}/{n_seg}")
            if not grabar(cam["url"], path, seg_s):
                continue
            rel = os.path.relpath(path, args.out)
            manifest["clips"].append({
                "clip": rel,
                "cam": cam_id,
                "etiqueta": cam.get("etiqueta", ""),
                "seconds": seg_s,
                "frames": None,   # se rellena al construir la referencia
            })

    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)

    # `bench.py` acepta {"clips": [...]} pero necesita rutas, no dicts: se genera también
    # la lista plana que consume `_manifest_clips`.
    flat = {"clips": [c["clip"] for c in manifest["clips"]],
            "detalle": manifest["clips"]}
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump({**flat, "created_at": manifest["created_at"]}, fh,
                  indent=2, ensure_ascii=False)
    print(f"manifest -> {manifest_path}  ({len(manifest['clips'])} clips)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
