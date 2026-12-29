"""Reproceso multiframe/ROI de la evidencia `sin_rostro` (spec 34).

Las evidencias guardadas como `sin_rostro` (recortes y frames completos en
`motor/photo_evidence/<local>/<cam>/<foto_id>.jpg` + sidecar en
`motor/caras/<local>/<cam>/sin_rostro/*.json`) son una segunda oportunidad:

- se recorta la zona de interés (cuerpo `body_bbox` o ROI guardada) y se amplía
  hasta `--min-side` píxeles, para que una cara pequeña/lejana se vea mejor;
- se re-ejecuta el detector a resolución alta sobre esa región;
- si aparece una cara, se guarda como crop en
  `motor/caras/sinclasificar/<local>/<cam>/` (mismo contrato que
  `procesa_video.py`), para que el clasificador normal la identifique o cree
  una persona con evidencia. No se toca la BD directamente.

Idempotente por evidencia (`foto_id`/`clave`) mediante un estado en
`motor/logs/reproceso_sin_rostro.json`. El proceso es manual y acotado
(`--limite`) para no competir con la inferencia en vivo.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time

from motor.audit import ventana as _v

DEF_ESTADO = os.path.join("motor", "logs", "reproceso_sin_rostro.json")
DEF_DET_SIZE = 1280
DEF_MIN_SIDE = 640
DEF_MIN_SCORE = 0.30


def _cargar_estado(ruta: str, path: str) -> dict:
    p = path if os.path.isabs(path) else os.path.join(ruta, path)
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"evidencias": {}}


def _guardar_estado(ruta: str, path: str, estado: dict) -> None:
    p = path if os.path.isabs(path) else os.path.join(ruta, path)
    tmp = p + ".tmp"
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(estado, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _box_a_pixeles(img, box, *, margin: float = 0.10):
    """Convierte una caja (normalizada 0..1 o en píxeles) a (x1,y1,x2,y2)."""
    shape = getattr(img, "shape", None)
    try:
        h, w = int(shape[0]), int(shape[1])
    except (TypeError, ValueError, IndexError):
        return None
    if h <= 0 or w <= 0 or box is None:
        return None
    try:
        if len(box) != 4:
            return None
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if max(abs(x1), abs(y1), abs(x2), abs(y2)) > 1.5:
        x1, y1, x2, y2 = x1 / w, y1 / h, x2 / w, y2 / h
    if x2 <= x1 or y2 <= y1:
        return None
    bw, bh = x2 - x1, y2 - y1
    x1 = max(0.0, x1 - bw * margin)
    y1 = max(0.0, y1 - bh * margin)
    x2 = min(1.0, x2 + bw * margin)
    y2 = min(1.0, y2 + bh * margin)
    px1, py1 = max(0, int(x1 * w)), max(0, int(y1 * h))
    px2, py2 = min(w, int(round(x2 * w))), min(h, int(round(y2 * h)))
    if px2 - px1 < 16 or py2 - py1 < 16:
        return None
    return (px1, py1, px2, py2)


def recortar_region(img, box=None, *, min_side: int = DEF_MIN_SIDE):
    """Recorta la región de interés y la amplía si es más pequeña que `min_side`.

    `box` es `body_bbox`/ROI del sidecar (normalizada o en píxeles). Sin caja
    válida se usa el frame completo. La ampliación es CUBIC (barata) y ayuda al
    detector con caras pequeñas. Devuelve el recorte (o el mismo `img`).
    """
    rect = _box_a_pixeles(img, box) if box is not None else None
    crop = img
    if rect is not None:
        x1, y1, x2, y2 = rect
        try:
            crop = img[y1:y2, x1:x2]
        except Exception:  # noqa: BLE001
            crop = img
    if crop is img or not min_side or min_side <= 0:
        return crop
    try:
        import cv2
        h, w = crop.shape[:2]
        lado = max(h, w)
        if lado <= 0 or lado >= min_side:
            return crop
        s = min_side / float(lado)
        return cv2.resize(crop, (max(1, int(round(w * s))), max(1, int(round(h * s)))),
                          interpolation=cv2.INTER_CUBIC)
    except Exception:  # noqa: BLE001
        return crop


def listar_evidencias(ruta: str, local_id: str, *, since=None, until=None,
                      camera: str | None = None) -> list[dict]:
    """Sidecars `sin_rostro` de la instancia dentro de la ventana pedida."""
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    # Los sidecars viven en motor/caras/.../sin_rostro/ mientras esperan la
    # ingesta; una vez persistidos se archivan en motor/avist_sidecar/<local>/.
    patrones = [
        os.path.join(ruta, "motor", "caras", str(local_id), "*",
                     "sin_rostro", "*.json"),
        os.path.join(ruta, "motor", "avist_sidecar", str(local_id), "*.json"),
    ]
    out: list[dict] = []
    vistas: set[str] = set()
    for patron in patrones:
        for path in sorted(glob.glob(patron)):
            try:
                with open(path, encoding="utf-8") as fh:
                    side = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(side, dict):
                continue
            if str(side.get("estado") or "") != "sin_rostro":
                continue
            # Presencia sin cara (`sin_cara`, n_caras=0): no hay nada que
            # re-detectar. Antes consumía el 95 % del presupuesto diario
            # (medido 2026-12-29: 400 atenciones, 18 con cara).
            if (side.get("n_caras") is not None
                    and int(side.get("n_caras") or 0) <= 0):
                continue
            cam = str(side.get("camera_id") or
                      os.path.basename(os.path.dirname(os.path.dirname(path))))
            if camera and cam not in {c.strip() for c in str(camera).split(",") if c.strip()}:
                continue
            ts = _v.ts_de(side, "ts", "capture_ts", "ts_ini")
            if not _v.en_ventana(ts, t0, t1):
                continue
            ident = str(side.get("clave") or side.get("foto_id") or path)
            if ident in vistas:
                continue
            vistas.add(ident)
            side = dict(side)
            side["_path"] = path
            side["_camera"] = cam
            side["_ts"] = ts
            # Archivo de ingesta: el nombre es el id de `fotos` y el frame
            # original quedó en admin/fotos_originales/<id>.jpg.
            base = os.path.basename(path)
            if os.path.basename(os.path.dirname(path)) == str(local_id) \
                    and os.path.basename(os.path.dirname(os.path.dirname(path))) == "avist_sidecar":
                try:
                    side["_foto_db_id"] = int(os.path.splitext(base)[0])
                except ValueError:
                    pass
            out.append(side)
    # Primero las caras más grandes: el presupuesto (--limite) cunde más.
    try:
        out.sort(key=lambda s: float(s.get("mejor_lado_px") or 0.0),
                 reverse=True)
    except (TypeError, ValueError):
        pass
    return out


def _ruta_evidencia(ruta: str, local_id: str, cam: str, foto_id: str,
                    *, foto_db_id=None) -> str:
    """Frame original de la evidencia: primero `fotos_originales/<id>.jpg` y
    después el staging `photo_evidence/<local>/<cam>/<foto_id>.jpg`."""
    if foto_db_id:
        p = os.path.join(ruta, "admin", "fotos_originales", f"{int(foto_db_id)}.jpg")
        if os.path.isfile(p):
            return p
    return os.path.join(ruta, "motor", "photo_evidence", str(local_id),
                        str(cam), f"{foto_id}.jpg")


def _default_analyze(img, det_size: int, min_score: float):
    from motor.core.model import analyze
    return analyze(img, det_size=(det_size, det_size), min_score=min_score)


def reprocesar(ruta: str, local_id: str, *, since=None, until=None,
               camera: str | None = None, limite: int = 200,
               min_side: int = DEF_MIN_SIDE, det_size: int = DEF_DET_SIZE,
               min_score: float = DEF_MIN_SCORE,
               estado_path: str = DEF_ESTADO,
               analyze_fn=None, guardar_fn=None,
               forzar: bool = False, dry_run: bool = False,
               leer_fn=None) -> dict:
    """Reprocesa evidencias `sin_rostro` y devuelve el informe del lote.

    `analyze_fn(img, det_size, min_score)` y `guardar_fn(...)` son inyectables
    para probar sin modelos ni disco.
    """
    analyze_fn = analyze_fn or _default_analyze
    leer_fn = leer_fn or _leer_imagen
    if guardar_fn is None:
        try:
            from motor.procesa_video import guardar_cara
            guardar_fn = guardar_cara
        except Exception:  # noqa: BLE001
            guardar_fn = None

    estado = _cargar_estado(ruta, estado_path)
    hechas = estado.setdefault("evidencias", {})
    evidencias = listar_evidencias(ruta, local_id, since=since, until=until,
                                   camera=camera)
    atendidas = 0
    con_caras = 0
    guardadas = 0
    omitidas = 0
    detalle: list[dict] = []
    cfg = None

    for side in evidencias:
        if atendidas >= max(0, int(limite)):
            break
        foto_id = str(side.get("foto_id") or "")
        clave = str(side.get("clave") or foto_id or side.get("_path") or "")
        if not clave:
            continue
        if not forzar and clave in hechas:
            omitidas += 1
            continue
        atendidas += 1
        cam = str(side.get("_camera") or "")
        if not foto_id and not side.get("_foto_db_id"):
            hechas[clave] = {"resultado": "sin_foto_id", "ts": time.time()}
            detalle.append({"clave": clave, "camera_id": cam, "resultado": "sin_foto_id"})
            continue
        ev_path = _ruta_evidencia(ruta, local_id, cam, foto_id,
                                  foto_db_id=side.get("_foto_db_id"))
        if not os.path.isfile(ev_path):
            hechas[clave] = {"resultado": "sin_evidencia", "ts": time.time()}
            detalle.append({"clave": clave, "camera_id": cam, "resultado": "sin_evidencia"})
            continue
        img = leer_fn(ev_path)
        if img is None:
            hechas[clave] = {"resultado": "imagen_ilegible", "ts": time.time()}
            detalle.append({"clave": clave, "camera_id": cam,
                            "resultado": "imagen_ilegible"})
            continue
        box = side.get("body_bbox") or side.get("face_bbox")
        region = recortar_region(img, box, min_side=min_side)
        try:
            faces = analyze_fn(region, det_size, min_score) or []
        except Exception as exc:  # noqa: BLE001
            hechas[clave] = {"resultado": "error_analisis", "error": str(exc)[:200],
                             "ts": time.time()}
            detalle.append({"clave": clave, "camera_id": cam,
                            "resultado": "error_analisis"})
            continue
        n = len(faces)
        resultado = "con_cara" if n else "sin_cara"
        if n:
            con_caras += 1
            if not dry_run and guardar_fn is not None:
                if cfg is None:
                    try:
                        from motor.core.config import Config
                        cfg = Config.from_env(ruta)
                    except Exception:  # noqa: BLE001
                        cfg = None
                if cfg is not None:
                    stem = f"repro_{foto_id or side.get('_foto_db_id')}"
                    segs = 0.0
                    buf: list = []
                    for idx, face in enumerate(faces):
                        archivo = f"{cam}_{stem}"
                        try:
                            r = guardar_fn(ruta, str(local_id), cam, archivo,
                                           region, face, segs, cfg, buf,
                                           face_idx=idx)
                        except Exception:  # noqa: BLE001
                            continue
                        if r == "saved":
                            guardadas += 1
        hechas[clave] = {
            "resultado": resultado, "n_caras": n, "camera_id": cam,
            "foto_id": foto_id, "ts": time.time(),
        }
        detalle.append({"clave": clave, "camera_id": cam,
                        "resultado": resultado, "n_caras": n})

    if not dry_run:
        _guardar_estado(ruta, estado_path, estado)
    return {
        "evidencias": len(evidencias),
        "atendidas": atendidas,
        "con_caras": con_caras,
        "guardadas": guardadas,
        "omitidas": omitidas,
        "dry_run": bool(dry_run),
        "detalle": detalle,
    }


def _leer_imagen(path: str):
    try:
        import cv2
        return cv2.imread(path)
    except Exception:  # noqa: BLE001
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default="1")
    ap.add_argument("--since", default="-24h",
                    help="ventana de evidencias (ISO, epoch, -24h, hoy)")
    ap.add_argument("--until", default=None)
    ap.add_argument("--camera", default=None)
    ap.add_argument("--limite", type=int, default=200,
                    help="máximo de evidencias a reprocesar en este lote")
    ap.add_argument("--min-side", type=int, default=DEF_MIN_SIDE)
    ap.add_argument("--det-size", type=int, default=DEF_DET_SIZE)
    ap.add_argument("--min-score", type=float, default=DEF_MIN_SCORE)
    ap.add_argument("--estado", default=DEF_ESTADO)
    ap.add_argument("--forzar", action="store_true",
                    help="reprocesa aunque ya conste en el estado")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(_normalizar_since(argv))

    rep = reprocesar(
        args.ruta, args.local_id, since=args.since, until=args.until,
        camera=args.camera, limite=args.limite, min_side=args.min_side,
        det_size=args.det_size, min_score=args.min_score,
        estado_path=args.estado, forzar=args.forzar, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"Evidencias: {rep['evidencias']} · atendidas: {rep['atendidas']} · "
              f"con cara: {rep['con_caras']} · guardadas: {rep['guardadas']} · "
              f"omitidas: {rep['omitidas']}")
        for d in rep["detalle"]:
            print(" ", d)
    return 0


def _normalizar_since(argv: list[str] | None) -> list[str]:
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
                break
    return args


if __name__ == "__main__":
    sys.exit(main())
