#!/usr/bin/env python3
"""Inventario por cámara del pipeline de stream (SOLO LECTURA).

Cruza tres fuentes:

1. el estado del runner (``motor/logs/stream_status.json``): perfil leído,
   tasas decodificada/procesada, edad del frame, reconexiones y errores;
2. la API CGI Dahua (opcional): modelo, resolución/fps/bitrate/GOP/códec
   *configurados*;
3. el códec y resolución *efectivos* que reporta el capturador.

NUNCA imprime URLs, hosts ni credenciales: la URL se lee de la BD sólo para
consultar la API y el resultado se sanea. La causa se propone a partir de las
mediciones; si no hay datos suficientes se dice, no se adivina.

Uso:
    python3 -m motor.audit.inventario_stream --ruta .
    python3 -m motor.audit.inventario_stream --ruta . --cam 17 --json
    python3 -m motor.audit.inventario_stream --ruta . --no-camera-api
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import sys

from motor.audit.medir_captura import cargar_status


def _cargar_herramienta_dahua():
    """Importa ``tools/camaras_dahua.py`` sin convertirlo en paquete."""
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


def _num(valor, defecto=None):
    try:
        return float(valor)
    except (TypeError, ValueError):
        return defecto


def diagnostico(fila: dict) -> list[str]:
    """Causas probables a partir de las métricas (sin adivinar sin datos)."""
    causas: list[str] = []
    edad = _num(fila.get("frame_age_s"))
    if edad is not None and edad > 10.0:
        causas.append(f"sin frames {edad:.0f}s")
    dec = _num(fila.get("decoded_fps_60s"))
    src = _num(fila.get("source_fps"))
    if dec is not None and src and src > 0 and dec < 0.9 * src:
        causas.append(f"decodifica {dec:.1f} de {src:.1f} fps de la fuente")
    proc = _num(fila.get("processed_fps_60s"))
    if proc is not None and dec is not None and dec > 0 and proc < 0.7 * dec:
        causas.append(f"procesa {proc:.1f} fps de {dec:.1f} decodificados")
    motivos = fila.get("reconnect_reasons") or {}
    if motivos:
        top = max(motivos.items(), key=lambda kv: kv[1])
        causas.append(f"reconexiones: {top[0]} ({top[1]})")
    errores = fila.get("errors_by_category") or {}
    hevc = {k: v for k, v in errores.items() if k.startswith("hevc_")}
    if hevc:
        total = sum(hevc.values())
        causas.append(f"{total} errores HEVC ({max(hevc, key=hevc.get)})")
    return causas


def _filas_desde_status(status: dict) -> dict[str, dict]:
    """Indexa el estado del runner por camera_id con claves estables."""
    filas: dict[str, dict] = {}
    elapsed = _num(status.get("elapsed_s"), 0.0) or 0.0
    for cam in status.get("cameras") or []:
        if not isinstance(cam, dict):
            continue
        cid = str(cam.get("camera_id"))
        frames = int(cam.get("frames") or 0)
        captura = cam.get("capture") if isinstance(cam.get("capture"), dict) else {}
        filas[cid] = {
            "camera_id": cid,
            "local_id": cam.get("local_id"),
            "fps_configurado": cam.get("fps"),
            "stream_profile": cam.get("stream_profile") or {},
            "frames_procesados": frames,
            "processed_fps": (round(frames / elapsed, 2)
                              if elapsed > 0 else None),
            "processed_fps_60s": (cam.get("processed_fps_60s")
                                  if cam.get("processed_fps_60s") is not None
                                  else captura.get("processed_fps_60s")),
            "frame_age_s": cam.get("frame_age_s"),
            "reconnects": int(cam.get("reconnects") or 0),
            "last_error": cam.get("last_error") or "",
            "capture_dropped": cam.get("capture_dropped"),
            "capture_lag_s": cam.get("capture_lag_s"),
            "backend": captura.get("backend"),
            "transport": captura.get("transport"),
            "codec_efectivo": captura.get("codec") or "",
            "resolucion_efectiva": (
                f"{captura.get('width')}x{captura.get('height')}"
                if captura.get("width") and captura.get("height") else ""),
            "source_fps": captura.get("source_fps"),
            "decoded_fps_60s": captura.get("decoded_fps_60s"),
            "decoded_fps_15s": captura.get("decoded_fps_15s"),
            "decoder_threads": captura.get("decoder_threads"),
            "reconnect_reasons": captura.get("reconnect_reasons") or {},
            "errors_by_category": captura.get("errors_by_category") or {},
            "time_to_first_frame_s": captura.get("time_to_first_frame_s"),
            "connected_total_s": captura.get("connected_total_s"),
            "frame_age_p95_s": captura.get("frame_age_p95_s"),
            "lag_p95_s": captura.get("lag_p95_s"),
            "child_restarts": captura.get("child_restart_count"),
        }
    return filas


def _config_api(tool, camara_id: str, camaras: dict[str, str],
                transport=None, http_port: int = 80) -> dict:
    """Configuración del main stream según la API, ya saneada."""
    url = camaras.get(str(camara_id))
    if tool is None or not url:
        return {"config_error": "API no disponible"}
    try:
        info = tool.do_show(str(camara_id), url, transport or tool.default_transport,
                            http_port)
    except Exception as exc:  # noqa: BLE001
        return {"config_error": tool.sanitize_error(exc)[:120]}
    return {
        "modelo": str(info.get("device_type") or "").replace("type=", ""),
        "resolucion_configurada": info.get("resolucion"),
        "fps_configurado_api": _num(info.get("fps")),
        "bitrate_kbps": _num(info.get("bitrate")),
        "codec_configurado": info.get("codec"),
        "gop": _num(info.get("gop")),
    }


def construir_inventario(ruta: str = ".", *, local_id: str = "1",
                         with_camera_api: bool = True,
                         solo: set[str] | None = None) -> list[dict]:
    status = cargar_status(ruta)
    filas = _filas_desde_status(status)
    tool = None
    camaras: dict[str, str] = {}
    if with_camera_api:
        tool = _cargar_herramienta_dahua()
        if tool is not None:
            try:
                for c in tool.load_camaras_ws(os.path.abspath(ruta)):
                    camaras[str(c.get("cam"))] = c.get("url") or ""
            except Exception:  # noqa: BLE001 — sin BD, se sigue sin API
                camaras = {}
    salida: list[dict] = []
    for cid in sorted(filas, key=lambda c: (len(c), c)):
        if solo and cid not in solo:
            continue
        fila = dict(filas[cid])
        if with_camera_api:
            fila.update(_config_api(tool, cid, camaras))  # type: ignore[arg-type]
        fila["causa"] = "; ".join(diagnostico(fila)) or "sin anomalía medida"
        salida.append(fila)
    return salida


def _tabla(cabeceras: list[str], filas: list[list]) -> str:
    celdas = [[str(c) for c in cabeceras]]
    celdas += [["—" if v is None or v == "" else str(v) for v in fila]
               for fila in filas]
    anchos = [max(len(fila[i]) for fila in celdas) for i in range(len(cabeceras))]
    salida = []
    for i, fila in enumerate(celdas):
        salida.append("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            salida.append("  ".join("-" * a for a in anchos))
    return "\n".join(salida)


def imprimir(filas: list[dict]) -> None:
    if not filas:
        print("(sin cámaras en el estado del runner)")
        return
    tabla = [[
        f["camera_id"], f.get("modelo") or "—",
        f.get("stream_profile", {}).get("subtype") or "—",
        f.get("codec_configurado") or f.get("codec_efectivo") or "—",
        f.get("resolucion_configurada") or f.get("resolucion_efectiva") or "—",
        f.get("fps_configurado_api") or f.get("fps_configurado"),
        f.get("source_fps"), f.get("decoded_fps_60s"),
        f.get("processed_fps_60s"), f.get("frame_age_s"),
        f.get("reconnects"), f.get("transport"),
    ] for f in filas]
    print(_tabla(["Cam", "Modelo", "Sub", "Códec", "Resolución", "fps_cfg",
                  "fps_src", "dec60", "proc60", "edad_s", "recon", "transp"],
                 tabla))
    print("\nCausa por cámara:")
    for f in filas:
        print(f"  {f['camera_id']}: {f['causa']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto")
    ap.add_argument("--local-id", default="1", help="instancia local")
    ap.add_argument("--cam", default=None, help="ids separados por coma")
    ap.add_argument("--no-camera-api", action="store_true",
                    help="no consultar la API Dahua (solo estado del runner)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    solo = {c.strip() for c in args.cam.split(",")} if args.cam else None
    filas = construir_inventario(
        args.ruta, local_id=args.local_id,
        with_camera_api=not args.no_camera_api, solo=solo)
    if args.json:
        print(json.dumps(filas, ensure_ascii=False, indent=2))
    else:
        imprimir(filas)
    return 0


if __name__ == "__main__":
    sys.exit(main())
