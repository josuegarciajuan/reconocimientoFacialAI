#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Re-evaluación periódica de presencias `sin_rostro` con cara (spec 34/50).

El directo publica como `sin_rostro` los pases `defer` que caducan (sesión sin
consenso, candidato sin confirmar, veto de pureza, cara pequeña...) y también
los descartes por calidad. Esas filas quedan huérfanas para siempre: cuando la
galería mejora (consolidación, fusiones, más plantillas) nadie vuelve a la
evidencia.

Este job (§ re-evaluación):
  1. selecciona los sidecars archivados `motor/avist_sidecar/<local>/*.json`
     con `estado=sin_rostro`, cara real (`n_caras>0`), lado >= `--min-side` y
     motivo de los que se pueden resolver después (defer/PENDING_*);
  2. re-embebe el recorte guardado (`admin/caras_procesadas/<foto>.jpg`) con
     el detector/ArcFace del motor;
  3. puntúa contra la galería actual (`face_enc_v2`, mejor coseno por persona
     entre sus plantillas) y exige match SEGURO (`--min-cos`, `--margin`);
  4. con `--apply`, entrega los aciertos a `tools/avist_reevaluar_asignar.php`
     que re-ingesta el sidecar con la persona (`avist_ingestar`: idempotente
     por clave, estancia, historial y sidecar archivado actualizado).

Sin `--apply` es un informe (no escribe nada). Por defecto escribe en JSONL
`motor/logs/reevaluacion_sin_rostro.jsonl` para auditoría.

Uso:
    python -m motor.audit.reevaluar_sin_rostro --ruta . --local 1 --since -48h
    python -m motor.audit.reevaluar_sin_rostro --ruta . --local 1 --apply
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import time

from motor.audit import ventana as _v

#: Motivos de `sin_rostro` que representan una cara REAL no resuelta.
_MOTIVOS_PENDIENTES = frozenset({
    "accumulating", "candidate_pending", "gray_pending", "profile_cascade",
    "profile_known", "pose_calib_low", "reinforce_skipped",
    "small_face_existing", "blurred_pending_improvement",
    "low_faceness_pending_improvement", "purity_quarantine_veto",
})

#: Estados de evidencia que esperan resolución posterior.
_EVIDENCE_PENDIENTES = ("PENDING_CONSENSUS", "PENDING_IMPROVEMENT",
                        "UNIDENTIFIED")

DEF_DET_SIZE = 640
DEF_MIN_DET = 0.30
DEF_MIN_SIDE = 40.0
DEF_MIN_COS = 0.55
DEF_MARGIN = 0.07
DEF_LIMITE = 100


def motivo_pendiente(registro: dict) -> bool:
    """¿El `sin_rostro` es una cara real que puede resolverse después?"""
    rs = str(registro.get("reason") or "").strip().lower()
    base = rs.split(":", 1)[0]
    if base in _MOTIVOS_PENDIENTES:
        return True
    ev = str(registro.get("evidence_state") or "").strip().upper()
    return ev in _EVIDENCE_PENDIENTES


def listar_candidatos(ruta: str, local: str, *, since=None, until=None,
                      camera: str | None = None,
                      min_side: float = DEF_MIN_SIDE) -> list[dict]:
    """Sidecars archivados que son candidatos a re-evaluación.

    Devuelve los registros con `_foto_db_id` (id de la fila `fotos`, es el
    nombre del archivo) y `_clave`, ordenados por lado de cara descendente
    (primero las que más se pueden reconocer).
    """
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    pat = os.path.join(str(ruta), "motor", "avist_sidecar", str(local),
                       "*.json")
    out: list[dict] = []
    for path in sorted(glob.glob(pat)):
        try:
            with open(path, encoding="utf-8") as fh:
                side = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(side, dict):
            continue
        if str(side.get("estado") or "") != "sin_rostro":
            continue
        # Presencia sin cara (`sin_cara`): nunca fue una cara.
        if int(side.get("n_caras") or 0) <= 0:
            continue
        if not motivo_pendiente(side):
            continue
        try:
            lado = float(side.get("mejor_lado_px") or 0.0)
        except (TypeError, ValueError):
            lado = 0.0
        if lado < float(min_side):
            continue
        cam = str(side.get("camera_id") or "")
        if camera and cam not in {c.strip() for c in str(camera).split(",")
                                  if c.strip()}:
            continue
        ts = _v.ts_de(side, "ts_ini", "ts", "capture_ts")
        if not _v.en_ventana(ts, t0, t1):
            continue
        try:
            foto_db_id = int(os.path.splitext(os.path.basename(path))[0])
        except ValueError:
            continue
        out.append({
            "_path": path,
            "_foto_db_id": foto_db_id,
            "_clave": str(side.get("clave") or ""),
            "_camera": cam,
            "_lado": lado,
        })
    out.sort(key=lambda r: r["_lado"], reverse=True)
    # Varias fotos pueden colgar del mismo avistamiento (misma `clave`): se
    # propone una sola vez (la de mayor lado, ya ordenada).
    vistos: set[str] = set()
    unicos: list[dict] = []
    for r in out:
        clave = r["_clave"] or f"foto:{r['_foto_db_id']}"
        if clave in vistos:
            continue
        vistos.add(clave)
        unicos.append(r)
    return unicos


def _leer_imagen(path: str):
    try:
        import cv2
        return cv2.imread(path)
    except Exception:  # noqa: BLE001
        return None


def _default_analyze(img, det_size: int, min_score: float):
    from motor.core.model import analyze
    return analyze(img, det_size=(det_size, det_size), min_score=min_score)


def embeber_crop(ruta: str, foto_db_id: int, *, analyze_fn=None,
                 det_size: int = DEF_DET_SIZE,
                 min_score: float = DEF_MIN_DET, leer_fn=None):
    """Re-embebe el recorte del panel; devuelve `(emb, det_score)` o None."""
    analyze_fn = analyze_fn or _default_analyze
    leer_fn = leer_fn or _leer_imagen
    path = os.path.join(str(ruta), "admin", "caras_procesadas",
                        f"{int(foto_db_id)}.jpg")
    if not os.path.isfile(path):
        return None
    img = leer_fn(path)
    if img is None:
        return None
    try:
        faces = analyze_fn(img, det_size, min_score) or []
    except Exception:  # noqa: BLE001
        return None
    if not faces:
        return None
    try:
        face = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
        emb = face.embedding
    except Exception:  # noqa: BLE001
        return None
    try:
        import numpy as np
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        if n <= 1e-9:
            return None
        return (v / n), float(getattr(face, "det_score", 0.0) or 0.0)
    except Exception:  # noqa: BLE001
        return None


def cargar_galeria(ruta: str, local: str) -> dict:
    """`{cod: matriz (n, d) normalizada}` de la galería actual."""
    import numpy as np
    from motor.core.store import FaceStore
    path = os.path.join(str(ruta), "motor", "bbdd_reconocimiento",
                        str(local), "face_enc_v2")
    if not os.path.isfile(path):
        return {}
    try:
        st = FaceStore(path)
    except Exception:  # noqa: BLE001
        return {}
    out: dict = {}
    for cod in st.persons():
        try:
            E = st.person_encodings(cod)
        except Exception:  # noqa: BLE001
            continue
        if E is None:
            continue
        A = np.asarray(E, dtype=np.float32).reshape(len(E), -1)
        if not len(A):
            continue
        A = A / np.maximum(np.linalg.norm(A, axis=1, keepdims=True), 1e-9)
        out[cod] = A
    return out


def puntuar(emb, galeria: dict, *, exclude: set | None = None
            ) -> list[tuple[float, str]]:
    """Lista (coseno, cod) ordenada por mejor coseno de cada persona."""
    import numpy as np
    if emb is None or not galeria:
        return []
    v = np.asarray(emb, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    if n <= 1e-9:
        return []
    v = v / n
    out = []
    for cod, A in galeria.items():
        if exclude and cod in exclude:
            continue
        try:
            out.append((float(np.max(A @ v)), cod))
        except Exception:  # noqa: BLE001
            continue
    out.sort(reverse=True)
    return out


def _runner_bd(ruta: str):
    """Runner de la BD del proyecto (o None si no se puede)."""
    try:
        from motor.core.identity_db import mysql_runner
        return mysql_runner(str(ruta))
    except Exception:  # noqa: BLE001
        return None


def estado_en_bd(runner, clave: str) -> str:
    """Estado actual del avistamiento en la BD (`''` si no se puede saber).

    El sidecar archivado es un retrato del momento de la ingesta: la sesión
    puede haberse resuelto después y la BD ya tenerlo `asignado`. Sin esta
    comprobación se re-proponían avistamientos ya resueltos (medido 2026-12-29:
    2 de 3 propuestas ya estaban asignadas).
    """
    if runner is None or not clave:
        return ""
    try:
        filas = runner(
            "SELECT estado FROM avistamientos WHERE clave = ? LIMIT 1",
            [clave])
    except Exception:  # noqa: BLE001
        return ""
    if not filas:
        return ""
    return str(filas[0][0] or "").strip().lower()


def reevaluar(ruta: str, local: str, *, since=None, until=None,
              camera: str | None = None, limite: int = DEF_LIMITE,
              min_side: float = DEF_MIN_SIDE, min_cos: float = DEF_MIN_COS,
              margin: float = DEF_MARGIN, analyze_fn=None, leer_fn=None,
              galeria: dict | None = None, dry_run: bool = True,
              aplicar_fn=None, estado_fn=None, log=print) -> dict:
    """Re-evalúa los `sin_rostro` con cara de la ventana y devuelve informe.

    `aplicar_fn(propuestas, ruta, local)` se inyecta en tests; por defecto
    invoca `tools/avist_reevaluar_asignar.php --apply`. `estado_fn(clave)`
    devuelve el estado en BD (por defecto, `mysql` del proyecto).
    """
    cands = listar_candidatos(ruta, local, since=since, until=until,
                              camera=camera, min_side=min_side)
    gal = galeria if galeria is not None else cargar_galeria(ruta, local)
    if estado_fn is None:
        runner = _runner_bd(ruta)
        if runner is not None:
            estado_fn = lambda clave: estado_en_bd(runner, clave)  # noqa: E731
    atendidas = 0
    sin_cara = 0
    sin_match = 0
    ya_resueltos = 0
    propuestas: list[dict] = []
    detalle: list[dict] = []
    for c in cands:
        if atendidas >= max(0, int(limite)):
            break
        # El sidecar puede estar obsoleto: si la BD ya no lo tiene `sin_rostro`
        # (la sesión se resolvió después), no se re-propone.
        if estado_fn is not None:
            estado = estado_fn(c["_clave"])
            if estado and estado != "sin_rostro":
                ya_resueltos += 1
                detalle.append({"foto_db_id": c["_foto_db_id"],
                                "clave": c["_clave"],
                                "resultado": "ya_resuelto",
                                "estado": estado})
                continue
        atendidas += 1
        emb = embeber_crop(ruta, c["_foto_db_id"], analyze_fn=analyze_fn,
                           leer_fn=leer_fn)
        if emb is None:
            sin_cara += 1
            detalle.append({"foto_db_id": c["_foto_db_id"],
                            "clave": c["_clave"], "resultado": "sin_cara"})
            continue
        vector, _det = emb
        scores = puntuar(vector, gal)
        if not scores:
            sin_match += 1
            continue
        best, cod = scores[0]
        second = scores[1][0] if len(scores) > 1 else 0.0
        if best < float(min_cos) or (best - second) < float(margin):
            sin_match += 1
            detalle.append({"foto_db_id": c["_foto_db_id"],
                            "clave": c["_clave"], "resultado": "sin_match",
                            "best": round(best, 3), "cod": cod,
                            "second": round(second, 3)})
            continue
        propuestas.append({
            "clave": c["_clave"], "foto_id": c["_foto_db_id"],
            "persona_cod": cod, "score": round(float(best), 4),
            "second": round(float(second), 4),
        })
        detalle.append({"foto_db_id": c["_foto_db_id"], "clave": c["_clave"],
                        "resultado": "match", "best": round(best, 3),
                        "cod": cod, "second": round(second, 3)})
    aplicadas = 0
    errores = 0
    if propuestas and not dry_run:
        aplicar = aplicar_fn or _aplicar_php
        try:
            res = aplicar(propuestas, ruta, local)
            aplicadas = int((res or {}).get("aplicadas") or 0)
            errores = int((res or {}).get("errores") or 0)
            ya_resueltos += int((res or {}).get("ya_resueltos") or 0)
        except Exception as exc:  # noqa: BLE001
            log(f"[reevaluar] error al aplicar: {exc}")
            errores = len(propuestas)
    return {
        "candidatos": len(cands),
        "atendidas": atendidas,
        "ya_resueltos": ya_resueltos,
        "sin_cara": sin_cara,
        "sin_match": sin_match,
        "propuestas": propuestas,
        "aplicadas": aplicadas,
        "errores": errores,
        "dry_run": bool(dry_run),
        "detalle": detalle,
    }


def _aplicar_php(propuestas: list[dict], ruta: str, local: str) -> dict:
    """Entrega las propuestas al aplicador PHP (`avist_ingestar`)."""
    logs = os.path.join(str(ruta), "motor", "logs")
    os.makedirs(logs, exist_ok=True)
    entrada = os.path.join(
        logs, f"reevaluacion_{int(local)}_{int(time.time())}.jsonl")
    with open(entrada, "w", encoding="utf-8") as fh:
        for p in propuestas:
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
    script = os.path.join(str(ruta), "tools", "avist_reevaluar_asignar.php")
    cmd = ["php", script, f"--local={int(local)}", f"--input={entrada}",
           "--apply"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    aplicadas = 0
    errores = 0
    ya_resueltos = 0
    for ln in (out.stdout or "").splitlines():
        try:
            r = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if r.get("ok"):
            aplicadas += 1
        elif str(r.get("motivo") or "") == "ya_resuelto":
            ya_resueltos += 1
        else:
            errores += 1
    if out.returncode != 0 and not aplicadas and not errores:
        errores = len(propuestas)
    return {"aplicadas": aplicadas, "errores": errores,
            "ya_resueltos": ya_resueltos,
            "salida": (out.stdout or "")[-2000:],
            "error": (out.stderr or "")[-2000:]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local", default="1")
    ap.add_argument("--since", default="-48h")
    ap.add_argument("--until", default=None)
    ap.add_argument("--camera", default=None)
    ap.add_argument("--limite", type=int, default=DEF_LIMITE)
    ap.add_argument("--min-side", type=float, default=DEF_MIN_SIDE)
    ap.add_argument("--min-cos", type=float, default=DEF_MIN_COS)
    ap.add_argument("--margin", type=float, default=DEF_MARGIN)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(_normalizar_since(argv))
    rep = reevaluar(args.ruta, args.local, since=args.since, until=args.until,
                    camera=args.camera, limite=args.limite,
                    min_side=args.min_side, min_cos=args.min_cos,
                    margin=args.margin, dry_run=not args.apply)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"candidatos: {rep['candidatos']} · atendidas: {rep['atendidas']}"
              f" · ya_resueltos: {rep.get('ya_resueltos', 0)}"
              f" · sin_cara: {rep['sin_cara']} · sin_match: {rep['sin_match']}"
              f" · propuestas: {len(rep['propuestas'])}"
              f" · aplicadas: {rep['aplicadas']} · errores: {rep['errores']}"
              f"{' (dry-run)' if rep['dry_run'] else ''}")
        for p in rep["propuestas"]:
            print("  ", p)
    return 0


def _normalizar_since(argv: list[str] | None) -> list[str]:
    """`--since -48h` -> `--since=-48h` (argparse lo tomaría por una opción)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(args[:-1]):
        if arg in ("--since", "--until"):
            valor = args[i + 1]
            if valor.startswith("-"):
                try:
                    float(valor)
                    continue
                except ValueError:
                    pass
                args[i] = arg + "=" + valor
                del args[i + 1]
    return args


if __name__ == "__main__":
    raise SystemExit(main())
