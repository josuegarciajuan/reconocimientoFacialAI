#!/usr/bin/env python3
"""Medición PASIVA de la calibración por cámara (docs/specs/31).

No abre las cámaras ni mueve nada: lee la galería (`face_enc_v2`) y la BD de
fotos para describir, POR CÁMARA, lo que la instalación física está dando de
sí (poses, nitidez, volumen y tamaño de cara). Con eso propone valores iniciales
para `camaras.calib` y deja medido lo que SOLO se puede fijar delante de la
cámara (alcance máximo, pitch real del montaje, sensibilidad de disparo), que
requiere el ritual correspondiente de Templar.

Uso (solo lectura):
    python3 motor/audit/medir_calibracion_camaras.py [--local 1] [--json]

Salida: informe legible + (con --json) JSON con `propuestas` listo para revisar.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, RAIZ)

from motor.core.env import load_env  # noqa: E402
from motor.core.store import FaceStore  # noqa: E402

_RE_STREAM = re.compile(r"^stream:([^:\s]+):")


def _mysql(sql: str, env: dict) -> list[dict]:
    """Consulta de solo lectura con el cliente mysql y las creds del `.env`."""
    cmd = ["mysql", "-N", "-B", "-u", env.get("RF_DB_USER", "root"),
           env.get("RF_DB_NAME", "reconocimientofacial")]
    if env.get("RF_DB_PASS"):
        cmd.insert(1, "-p" + env["RF_DB_PASS"])
    try:
        r = subprocess.run(cmd + ["-e", sql], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    filas = []
    for linea in r.stdout.strip().splitlines():
        if not linea.strip():
            continue
        filas.append(linea.split("\t"))
    return filas


def _cam_de_fuente(src: str) -> str | None:
    m = _RE_STREAM.match(str(src or ""))
    return m.group(1) if m else None


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = max(0, min(len(vals) - 1, int(round((len(vals) - 1) * p))))
    return round(float(vals[k]), 1)


def medir(local: int, raiz: str | None = None) -> dict:
    raiz = os.path.abspath(raiz or RAIZ)
    env = load_env(raiz)
    store = FaceStore(os.path.join(
        raiz, "motor", "bbdd_reconocimiento", str(local), "face_enc_v2"))

    # 1) Galería: poses / nitidez / personas por cámara (fuente del encoding).
    cams: dict[str, dict] = {}
    for cod in store.persons():
        p = store.person(cod) or {}
        poses = p.get("poses") or []
        quality = p.get("quality") or []
        sources = p.get("sources") or []
        vistas = set()
        for i, src in enumerate(sources):
            cam = _cam_de_fuente(src)
            if not cam:
                continue
            d = cams.setdefault(cam, {
                "encodings": 0, "personas": set(),
                "poses": {}, "sharp": [], "sin_pose": 0,
            })
            d["encodings"] += 1
            d["personas"].add(cod)
            vistas.add(cam)
            pose = poses[i] if i < len(poses) else None
            if pose:
                d["poses"][str(pose)] = d["poses"].get(str(pose), 0) + 1
            else:
                d["sin_pose"] += 1
            if i < len(quality):
                try:
                    d["sharp"].append(float(quality[i]))
                except (TypeError, ValueError):
                    pass

    # 2) BD: fotos por cámara (volumen real) y tamaño de cara si está poblado.
    fotos = _mysql(
        "SELECT e.camara_id, COUNT(*), "
        "AVG(f.original_face_width), AVG(f.original_sharpness) "
        "FROM fotos f JOIN estancias e ON e.id = f.estancia_id "
        "GROUP BY e.camara_id ORDER BY e.camara_id", env)
    por_cam_db = {}
    for fila in fotos:
        if len(fila) < 4:
            continue
        cam = str(fila[0])
        def _num(x):
            try:
                return round(float(x), 1)
            except (TypeError, ValueError):
                return None
        por_cam_db[cam] = {"fotos": int(fila[1] or 0),
                           "face_w_media": _num(fila[2]),
                           "sharp_media": _num(fila[3])}

    # 3) Personas por cámara de nacimiento (fuente del alta del encoding).
    informe = {}
    for cam in sorted(set(cams) | set(por_cam_db), key=lambda c: int(c) if c.isdigit() else 0):
        g = cams.get(cam, {})
        sharp = list(g.get("sharp") or [])
        poses = dict(g.get("poses") or {})
        total_poses = sum(poses.values())
        frontal = poses.get("f", 0)
        informe[cam] = {
            "encodings": g.get("encodings", 0),
            "personas": len(g.get("personas") or ()),
            "poses": poses,
            "frac_frontal": round(frontal / total_poses, 3) if total_poses else None,
            "sharp_p10": _pct(sharp, 0.10),
            "sharp_p50": _pct(sharp, 0.50),
            **por_cam_db.get(cam, {}),
        }
    return informe


def propuestas(informe: dict, cfg=None) -> dict:
    """Valores iniciales por cámara a partir de lo medido (nunca "a ojo").

    Regla de prudencia: SOLO se propone BAJAR un umbral, y solo cuando la
    cámara está por debajo de él (si no, rechazaría sus propias caras). Subir
    umbrales exige el ritual presencial o el banco etiquetado (ritual E): una
    galería de 1-2 encodings no justifica endurecer nada.
    """
    from motor.core.config import Config

    cfg = cfg or Config()
    out = {}
    for cam, d in informe.items():
        prop = {}
        # Nitidez: si el p10 real de la cámara queda por debajo del umbral de
        # existencia global (x2 de margen), se propone un suelo derivado.
        p10 = d.get("sharp_p10")
        if p10 is not None:
            ideal_exist = round(max(8.0, p10 * 0.5), 1)
            if p10 < float(cfg.identity_min_sharpness) * 2:
                prop["identity_min_sharpness"] = ideal_exist
            ideal_admit = round(max(20.0, p10 * 0.8), 1)
            if p10 < float(cfg.min_sharpness) * 2:
                prop["min_sharpness"] = ideal_admit
        # Pose: si una fracción alta de las caras se etiqueta arriba/abajo
        # (arr/aba), el montaje está inclinado y el "frontal" del código (20°)
        # no es el de esa cámara. Se amplía la banda frontal; el valor exacto
        # lo fija el ritual F/A presencial. Solo se AMPLÍA (nunca se estrecha).
        poses = d.get("poses") or {}
        total = sum(poses.values())
        inclinadas = poses.get("arr", 0) + poses.get("aba", 0)
        if total >= 8 and inclinadas / total >= 0.30:
            prop["pitch_frontal"] = max(float(cfg.pitch_frontal), 30.0)
            prop["identity_max_pitch"] = max(float(cfg.identity_max_pitch), 40.0)
        # Tamaño de cara: solo si la BD tiene anchos reales de esa cámara.
        w = d.get("face_w_media")
        if w:
            if w * 1.1 < float(cfg.match_min_face_side):
                prop["match_min_face_side"] = int(max(48, min(240, round(w * 1.1))))
            if w * 0.75 < float(cfg.identity_gallery_min_side):
                prop["identity_gallery_min_side"] = int(max(32, round(w * 0.75)))
            if w * 0.55 < float(cfg.face_min_side):
                prop["face_min_side"] = int(max(24, round(w * 0.55)))
        out[cam] = prop
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Medición pasiva de calibración por cámara")
    ap.add_argument("--local", type=int, default=1)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--ruta", default=None,
                    help="raíz del proyecto (.env + face_enc_v2); por defecto la del script")
    args = ap.parse_args()

    informe = medir(args.local, args.ruta)
    prop = propuestas(informe)
    if args.json:
        print(json.dumps({"local": args.local, "por_camara": informe,
                          "propuestas": prop}, ensure_ascii=False, indent=2))
        return 0

    print(f"Local {args.local}: {len(informe)} cámaras con datos.\n")
    for cam, d in informe.items():
        print(f"· cámara {cam}: {d.get('fotos', 0)} fotos | "
              f"{d['encodings']} encodings / {d['personas']} personas | "
              f"frontal {d.get('frac_frontal')} | nitidez p10 {d.get('sharp_p10')} p50 {d.get('sharp_p50')}")
        print(f"    poses: {d['poses']}")
        if prop.get(cam):
            print(f"    propuesta: {prop[cam]}")
        else:
            print("    propuesta: (sin cambios: no hay señal para bajar umbrales)")
    print("\nSin datos suficientes para: pitch del montaje, alcance máximo y "
          "sensibilidad de disparo (requieren rituales A/B/C/F con alguien delante).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
