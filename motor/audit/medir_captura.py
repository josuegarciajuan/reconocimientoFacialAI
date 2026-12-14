#!/usr/bin/env python3
"""Captura y decodificación por cámara (SOLO LECTURA).

Mide tres cosas que deciden si el stream puede sostener el ritmo:

  1. LECTOR: fotogramas decodificados y fps efectivo por cámara. Se calculan de
     ``motor/logs/stream_status.json`` (``elapsed_s`` y ``cameras[].frames``),
     junto con reconexiones y último error del lector.
  2. DECODER: errores RTSP/HEVC en el journal del servicio ``rf-stream``
     (``journalctl -u rf-stream --since ...``). Cuenta las familias que más
     aparecen: ``RTP``, ``Could not find ref``, ``error while decoding`` y
     ``cu_qp``, además del total de líneas. El comando es inyectable/expuesto
     como función pura para poder testear sin journalctl.
  3. CARAS PUBLICADAS: mediana y p90 de ``face_side`` y ``det_score``, y
     distribución de pose (más mediana/p90 de ``yaw``/``pitch``) recorriendo
     ``motor/stream_published/<local>.jsonl``.

Degrada sin excepción: si falta el estado, el ledger o el journal, informa con
ceros/``None`` y sigue. No escribe nada en disco.

Uso:
    python3 -m motor.audit.medir_captura --ruta . --local-id 1
    python3 -m motor.audit.medir_captura --ruta . --local-id 1 --since -6h --json
    python3 -m motor.audit.medir_captura --ruta . --since "2026-12-07 08:00"
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import statistics
import subprocess
import sys

from motor.audit import ventana as _v

UNIDAD = "rf-stream"

#: Patrones del decoder y etiqueta de salida. La comparación no distingue
#: mayúsculas porque journalctl mezcla formatos de libav/ffmpeg.
PATRONES_DECODER = {
    "rtp": "rtp",
    "could_not_find_ref": "could not find ref",
    "error_decoding": "error while decoding",
    "cu_qp": "cu_qp",
    # Familia que aparecía sin medirse: entrada a mitad de GOP tras reconectar.
    "hevc_split_nal": "error splitting the input into nal units",
}


# ---------------------------------------------------------------------------
# Fuentes
# ---------------------------------------------------------------------------


def cargar_status(ruta: str) -> dict:
    """Estado del runner (``{}`` si no existe o está corrupto)."""
    path = os.path.join(ruta, "motor", "logs", "stream_status.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def cargar_ledger(ruta: str, local_id: str, *, since=None, until=None,
                  generation: str | None = None,
                  camera: str | None = None) -> list[dict]:
    """Ledger de publicaciones (ignora líneas corruptas), con filtros opcionales."""
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    path = os.path.join(ruta, "motor", "stream_published", f"{local_id}.jsonl")
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if not _v.coincide_generacion(rec, generation):
                    continue
                if not _v.coincide_camara(rec, camera):
                    continue
                if not _v.en_ventana(_v.ts_de(rec, "ts", "captured_at",
                                              "frame_ts"), t0, t1):
                    continue
                out.append(rec)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------------------
# Cálculo (funciones puras, testables sin cámara ni journal)
# ---------------------------------------------------------------------------


def fps_por_camara(status: dict) -> list[dict]:
    """Filas por cámara con frames, fps efectivo, reconexiones y último error."""
    try:
        elapsed = float(status.get("elapsed_s") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    filas = []
    for cam in status.get("cameras") or []:
        if not isinstance(cam, dict):
            continue
        cid = cam.get("camera_id")
        if cid is None:
            continue
        try:
            frames = int(cam.get("frames") or 0)
        except (TypeError, ValueError):
            frames = 0
        fps = round(frames / elapsed, 2) if elapsed > 0 else None
        last_error = cam.get("last_error") or cam.get("error") or ""
        captura = cam.get("capture") if isinstance(cam.get("capture"), dict) else {}
        filas.append({
            "camera_id": str(cid),
            "frames": frames,
            "fps_efectivo": fps,
            "reconnects": int(cam.get("reconnects") or 0),
            "last_error": str(last_error),
            # Métricas nuevas (vacías en estados antiguos sin `capture`).
            "frame_age_s": cam.get("frame_age_s"),
            "decoded_fps_60s": captura.get("decoded_fps_60s"),
            "decoded_fps_15s": captura.get("decoded_fps_15s"),
            "source_fps": captura.get("source_fps"),
            "codec": captura.get("codec") or "",
            "backend": captura.get("backend") or "",
            "transport": captura.get("transport") or "",
            "reconnect_reasons": captura.get("reconnect_reasons") or {},
            "errors_by_category": captura.get("errors_by_category") or {},
            "time_to_first_frame_s": captura.get("time_to_first_frame_s"),
            "connected_total_s": captura.get("connected_total_s"),
            "frame_age_p95_s": captura.get("frame_age_p95_s"),
            "lag_p95_s": captura.get("lag_p95_s"),
        })
    filas.sort(key=lambda f: (len(f["camera_id"]), f["camera_id"]))
    return filas


def leer_journal(since: str, unidad: str = UNIDAD, *,
                 runner=subprocess.run) -> list[str]:
    """Líneas del journal del servicio. Devuelve ``[]`` ante cualquier error."""
    cmd = ["journalctl", "-u", unidad, "--since", since, "--no-pager", "-o", "cat"]
    try:
        res = runner(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(res, "returncode", 1) != 0:
        return []
    return [ln for ln in str(getattr(res, "stdout", "") or "").splitlines() if ln.strip()]


def contar_errores_decoder(lineas: list[str]) -> dict:
    """Cuenta las familias de error conocidas y el total de líneas."""
    conteo = {k: 0 for k in PATRONES_DECODER}
    for linea in lineas:
        baja = linea.lower()
        for clave, patron in PATRONES_DECODER.items():
            if patron in baja:
                conteo[clave] += 1
    return {"lineas": len(lineas), **conteo}


def _percentil(valores: list[float], p: float) -> float | None:
    """Percentil con interpolación por índice (suficiente para auditoría)."""
    if not valores:
        return None
    vals = sorted(float(v) for v in valores)
    if len(vals) == 1:
        return round(vals[0], 3)
    k = max(0, min(len(vals) - 1, int(round((len(vals) - 1) * p))))
    return round(vals[k], 3)


def _resumen_numerico(valores: list[float]) -> dict:
    vals = [float(v) for v in valores if v is not None]
    return {
        "n": len(vals),
        "mediana": round(float(statistics.median(vals)), 3) if vals else None,
        "p90": _percentil(vals, 0.9),
    }


def estadisticas_publicadas(ledger: list[dict]) -> dict:
    """Mediana/p90 de tamaño y score; distribución de pose y yaw/pitch."""
    lados, scores, yaws, pitches = [], [], [], []
    poses = collections.Counter()
    for rec in ledger:
        try:
            if rec.get("face_side") is not None:
                lados.append(float(rec["face_side"]))
        except (TypeError, ValueError):
            pass
        try:
            if rec.get("det_score") is not None:
                scores.append(float(rec["det_score"]))
        except (TypeError, ValueError):
            pass
        poses[str(rec.get("pose") or "sin_pose")] += 1
        try:
            if rec.get("yaw") is not None:
                yaws.append(float(rec["yaw"]))
        except (TypeError, ValueError):
            pass
        try:
            if rec.get("pitch") is not None:
                pitches.append(float(rec["pitch"]))
        except (TypeError, ValueError):
            pass
    return {
        "publicaciones": len(ledger),
        "face_side": _resumen_numerico(lados),
        "det_score": _resumen_numerico(scores),
        "pose": dict(sorted(poses.items())),
        "yaw": _resumen_numerico(yaws),
        "pitch": _resumen_numerico(pitches),
    }


def construir_reporte(ruta: str, local_id: str, since: str, *,
                      lineas_journal: list[str] | None = None,
                      until=None, generation: str | None = None,
                      camera: str | None = None) -> dict:
    """Informe completo. Si ``lineas_journal`` es None, consulta journalctl."""
    status = cargar_status(ruta)
    if lineas_journal is None:
        lineas_journal = leer_journal(since)
    ledger = cargar_ledger(ruta, local_id, since=since, until=until,
                           generation=generation, camera=camera)
    return {
        "local_id": str(local_id),
        "since": since,
        "until": until,
        "generation": generation,
        "camera": camera,
        "elapsed_s": status.get("elapsed_s"),
        "camaras": fps_por_camara(status),
        "decoder": contar_errores_decoder(lineas_journal),
        "publicadas": estadisticas_publicadas(ledger),
    }


# ---------------------------------------------------------------------------
# Presentación
# ---------------------------------------------------------------------------


def _tabla(cabeceras: list[str], filas: list[list]) -> str:
    celdas = [[str(c) for c in cabeceras]]
    celdas += [[("—" if v is None or v == "" else str(v)) for v in fila]
               for fila in filas]
    anchos = [max(len(fila[i]) for fila in celdas) for i in range(len(cabeceras))]
    salida = []
    for i, fila in enumerate(celdas):
        salida.append("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            salida.append("  ".join("-" * a for a in anchos))
    return "\n".join(salida)


def imprimir(rep: dict) -> None:
    print(f"== Captura y decodificación — local {rep.get('local_id')} "
          f"(desde {rep.get('since')}) ==")
    print(f"transcurrido reportado: {rep.get('elapsed_s')} s")
    print("\nLector por cámara:")
    filas = [[c["camera_id"], c["frames"], c["fps_efectivo"],
              c.get("decoded_fps_60s"), c.get("source_fps"),
              c.get("frame_age_s"), c.get("reconnects"),
              c.get("time_to_first_frame_s"), c["last_error"][:40]]
             for c in rep.get("camaras") or []]
    if filas:
        print(_tabla(["Cámara", "frames", "fps_eff", "dec_fps60", "src_fps",
                      "edad_s", "reconex", "1er_frame", "último_error"], filas))
    else:
        print("  (sin cámaras en stream_status.json)")
    d = rep.get("decoder") or {}
    print("\nDecoder (journal rf-stream):")
    print(f"  líneas={d.get('lineas', 0)}  RTP={d.get('rtp', 0)}  "
          f"Could not find ref={d.get('could_not_find_ref', 0)}  "
          f"error while decoding={d.get('error_decoding', 0)}  "
          f"cu_qp={d.get('cu_qp', 0)}  split_nal={d.get('hevc_split_nal', 0)}")
    p = rep.get("publicadas") or {}
    print(f"\nCaras publicadas: {p.get('publicaciones', 0)}")
    for campo in ("face_side", "det_score"):
        r = p.get(campo) or {}
        print(f"  {campo}: n={r.get('n')} mediana={r.get('mediana')} "
              f"p90={r.get('p90')}")
    print(f"  pose: {p.get('pose') or {}}")
    for campo in ("yaw", "pitch"):
        r = p.get(campo) or {}
        print(f"  {campo}: n={r.get('n')} mediana={r.get('mediana')} "
              f"p90={r.get('p90')}")


def _normalizar_since(argv: list[str] | None) -> list[str]:
    """Convierte ``--since -6h`` en ``--since=-6h``.

    argparse interpreta ``-6h`` como una opción (empieza por guion), así que sin
    esto la forma natural de pasar la ventana relativa fallaría.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(args[:-1]):
        if arg == "--since":
            args[i] = "--since=" + args[i + 1]
            del args[i + 1]
            break
    return args


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto (default '.')")
    ap.add_argument("--local-id", default="1", help="instancia local (default 1)")
    ap.add_argument("--since", default="-6h",
                    help="ventana del journal y del ledger (default '-6h')")
    ap.add_argument("--until", default=None,
                    help="fin de la ventana del ledger (ISO, epoch; vacío = ahora)")
    ap.add_argument("--generation", default=None,
                    help="filtra las publicaciones por generación del runner")
    ap.add_argument("--camera", default=None,
                    help="filtra las publicaciones por cámara (coma)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(_normalizar_since(argv))

    rep = construir_reporte(args.ruta, args.local_id, args.since,
                            until=args.until, generation=args.generation,
                            camera=args.camera)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        imprimir(rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
