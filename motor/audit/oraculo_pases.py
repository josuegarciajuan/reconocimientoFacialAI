#!/usr/bin/env python3
"""Oráculo offline de pases sobre los clips de evidencia (SOLO LECTURA).

Construye una "verdad" automática de pases sin etiquetado humano y la cruza con
el ledger de publicaciones para medir ``recall_pases``:

  1. Lee los sidecars de ``motor/stream_clips/<local>/<cam>/*.json``. Si el
     sidecar indica rutas de fotogramas (``frame_paths``/``frames_paths``/
     ``frame_files``/``frames`` como lista de textos) se analizan esos frames;
     los frames se resuelven relativos a ``--ruta`` o al directorio del sidecar.
  2. Si un clip NO tiene frames usables, se degrada a **modo solo sidecar**: se
     estima un pase por clip con ``reasons`` que incluya ``"face"``. La salida
     avisa de forma explícita del modo y de cuántos clips quedaron degradados.
  3. Detección inyectable: ``--analyze auto`` (default) usa
     ``motor.core.model.analyze`` con ``det_size=(1280, 1280)`` y
     ``min_score=0.35``; ``--analyze none`` no detecta (solo sidecar);
     ``--dummy`` usa un analizador que no ve caras, para probar el flujo sin
     modelos.
  4. Agrupa detecciones de frames consecutivos en **pases** por IoU de bbox
     (``--iou-min``, defecto 0.3) con hueco temporal máximo (``--max-gap-s``,
     defecto 1.5) y **nunca** cruza ``event_id``. Por pase calcula lado máximo
     de cara, nitidez (``motor.core.quality.face_sharpness``) y nº de frames con
     cara.
  5. Cuenta los pases cuyo ``event_id`` aparece en el ledger con verdict
     publicado (``match``/``provisional``/``reinforce``) => ``recall_pases``.

Las funciones ``agrupar_pases`` y ``comparar`` son puras y se testean sin
modelos ni cámara.

Uso:
    python3 -m motor.audit.oraculo_pases --ruta . --local-id 1
    python3 -m motor.audit.oraculo_pases --ruta . --local-id 1 --analyze none
    python3 -m motor.audit.oraculo_pases --ruta . --local-id 1 --max-gap-s 2 --json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import types

from motor.audit import ventana as _v

VERDICTOS_PUBLICADOS = ("match", "provisional", "reinforce")
CLAVES_RUTAS_FRAMES = ("frame_paths", "frames_paths", "frame_files", "frame_imgs")


# ---------------------------------------------------------------------------
# Utilidades geométricas y de detección (puras)
# ---------------------------------------------------------------------------


def iou_bbox(a, b) -> float:
    """Intersection-over-Union de dos bboxes (x1, y1, x2, y2)."""
    ax1, ay1, ax2, ay2 = (float(v) for v in a)
    bx1, by1, bx2, by2 = (float(v) for v in b)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0.0 else 0.0


def _bbox(det) -> tuple[float, float, float, float] | None:
    """Extrae bbox de un dict o de un objeto con atributo ``bbox``."""
    raw = det.get("bbox") if isinstance(det, dict) else getattr(det, "bbox", None)
    if raw is None:
        return None
    try:
        vals = tuple(float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if len(vals) != 4:
        return None
    x1, y1, x2, y2 = vals
    if x2 < x1 or y2 < y1:
        return None
    return vals


def _lado(bbox) -> float:
    return max(float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1]))


def _det_score(det) -> float:
    raw = det.get("det_score") if isinstance(det, dict) else getattr(det, "det_score", 0.0)
    try:
        return float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# Agrupación en pases (pura)
# ---------------------------------------------------------------------------


def agrupar_pases(detecciones: list[dict], *, iou_min: float = 0.3,
                  max_gap_s: float = 1.5) -> list[dict]:
    """Agrupa detecciones en pases por IoU de bbox y continuidad temporal.

    Reglas:
      - Se procesa por ``event_id`` y ``ts`` crecientes; dos detecciones de
        eventos distintos NUNCA se mezclan.
      - Una detección se añade al pase abierto con mayor IoU contra su último
        bbox si ese IoU >= ``iou_min`` y el hueco temporal es <= ``max_gap_s``.
      - Si no encaja, abre un pase nuevo (cambio de persona o de presencia).

    Cada pase devuelto incluye ``lado_max``, ``nitidez`` (máxima del pase; la
    mejor evidencia), ``frames_con_cara`` y ``n_detecciones``.
    """
    validas = []
    for d in detecciones or []:
        bbox = _bbox(d)
        if bbox is None:
            continue
        try:
            ts = float(d.get("ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            frame_idx = int(d.get("frame_idx") or 0)
        except (TypeError, ValueError):
            frame_idx = 0
        validas.append({
            "event_id": str(d.get("event_id") or ""),
            "camera_id": str(d.get("camera_id") or ""),
            "ts": ts,
            "frame_idx": frame_idx,
            "bbox": bbox,
            "lado": _lado(bbox),
            "det_score": _det_score(d),
            "nitidez": (None if d.get("sharpness") is None
                        else float(d.get("sharpness") or 0.0)),
        })
    validas.sort(key=lambda d: (d["event_id"], d["ts"], d["frame_idx"]))

    abiertos: list[dict] = []
    for d in validas:
        mejor = None
        mejor_iou = 0.0
        for p in abiertos:
            if p["event_id"] != d["event_id"]:
                continue
            if d["ts"] - p["_ultimo_ts"] > max_gap_s:
                continue
            v = iou_bbox(d["bbox"], p["_ultimo_bbox"])
            if v > mejor_iou:
                mejor_iou, mejor = v, p
        if mejor is not None and mejor_iou >= iou_min:
            mejor["_dets"].append(d)
            mejor["_ultimo_bbox"] = d["bbox"]
            mejor["_ultimo_ts"] = d["ts"]
        else:
            abiertos.append({
                "event_id": d["event_id"],
                "camera_id": d["camera_id"],
                "_dets": [d],
                "_ultimo_bbox": d["bbox"],
                "_ultimo_ts": d["ts"],
            })

    pases = []
    for p in abiertos:
        dets = p["_dets"]
        frames = {d["frame_idx"] for d in dets}
        nitideces = [d["nitidez"] for d in dets if d["nitidez"] is not None]
        pases.append({
            "event_id": p["event_id"],
            "camera_id": p["camera_id"],
            "inicio_ts": round(min(d["ts"] for d in dets), 3),
            "fin_ts": round(max(d["ts"] for d in dets), 3),
            "n_detecciones": len(dets),
            "frames_con_cara": len(frames) if frames else len(dets),
            "lado_max": round(max(d["lado"] for d in dets), 1),
            "nitidez": round(max(nitideces), 1) if nitideces else None,
            "det_score_max": round(max(d["det_score"] for d in dets), 3),
            "bbox": [round(float(v), 1) for v in p["_ultimo_bbox"]],
            "origen": "deteccion",
        })
    pases.sort(key=lambda p: (p["camera_id"], p["inicio_ts"], p["event_id"]))
    return pases


def comparar(pases: list[dict], publicados: set[str]) -> dict:
    """Cruza pases del oráculo con los ``event_id`` publicados."""
    total = len(pases)
    ok = sum(1 for p in pases if str(p.get("event_id")) in publicados)
    return {
        "pases": total,
        "pases_publicados": ok,
        "recall_pases": round(ok / total, 3) if total else None,
    }


# ---------------------------------------------------------------------------
# Lectura de clips, frames y ledger
# ---------------------------------------------------------------------------


def cargar_sidecars(ruta: str, local_id: str, *, since=None, until=None,
                    generation: str | None = None,
                    camera: str | None = None) -> list[dict]:
    """Sidecars de clip con cámara y ruta de origen normalizadas.

    Filtros opcionales coherentes con `embudo_pases` (misma ventana/generación).
    """
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    patron = os.path.join(ruta, "motor", "stream_clips", str(local_id), "*", "*.json")
    out: list[dict] = []
    for path in glob.glob(patron):
        try:
            with open(path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        cam = meta.get("camera_id")
        if cam is None:
            cam = os.path.basename(os.path.dirname(path))
        meta = dict(meta)
        meta["_camera"] = str(cam)
        meta["_path"] = path
        if not _v.coincide_generacion(meta, generation):
            continue
        if not _v.coincide_camara(meta, camera):
            continue
        if not _v.en_ventana(_v.ts_de(meta, "created", "ts", "frame_ts",
                                      "started_at"), t0, t1):
            continue
        out.append(meta)
    return out


def cargar_publicados(ruta: str, local_id: str, *, since=None, until=None,
                      generation: str | None = None,
                      camera: str | None = None) -> set[str]:
    """``event_id`` del ledger con verdict publicado (con filtros opcionales)."""
    t0 = _v.parse_instante(since)
    t1 = _v.parse_instante(until)
    path = os.path.join(ruta, "motor", "stream_published", f"{local_id}.jsonl")
    vistos: set[str] = set()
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
                if not _v.coincide_generacion(rec, generation):
                    continue
                if not _v.coincide_camara(rec, camera):
                    continue
                if not _v.en_ventana(_v.ts_de(rec, "ts", "captured_at",
                                              "frame_ts"), t0, t1):
                    continue
                if rec.get("verdict") in VERDICTOS_PUBLICADOS:
                    ev = str(rec.get("event_id") or "")
                    if ev:
                        vistos.add(ev)
    except OSError:
        pass
    return vistos


def rutas_frames(meta: dict, ruta: str) -> list[str]:
    """Rutas de frame existentes declaradas por el sidecar (si las hay).

    Acepta ``frame_paths``/``frames_paths``/``frame_files``/``frame_imgs`` y,
    por compatibilidad, ``frames`` cuando es una lista de textos (los sidecars
    normales guardan ahí el NÚMERO de frames).
    """
    bruto = None
    for clave in CLAVES_RUTAS_FRAMES:
        valor = meta.get(clave)
        if isinstance(valor, list):
            bruto = valor
            break
    if bruto is None:
        valor = meta.get("frames")
        if isinstance(valor, list) and valor and all(isinstance(v, str) for v in valor):
            bruto = valor
    if not bruto:
        return []
    base = os.path.dirname(meta.get("_path") or "")
    out = []
    for item in bruto:
        if not isinstance(item, str):
            continue
        candidatos = ([item] if os.path.isabs(item)
                      else [os.path.join(ruta, item), os.path.join(base, item)])
        for cand in candidatos:
            if os.path.isfile(cand):
                out.append(cand)
                break
    return out


def _objeto_bbox(det):
    """Devuelve un objeto con ``.bbox`` (lo exige ``face_sharpness``)."""
    if not isinstance(det, dict):
        return det
    bbox = _bbox(det)
    return types.SimpleNamespace(bbox=tuple(int(round(v)) for v in (bbox or (0, 0, 0, 0))))


def analizar_clip(meta: dict, rutas: list[str], analyze_fn) -> list[dict]:
    """Detecta caras en los frames indicados y devuelve registros normalizados."""
    import cv2

    from motor.core.quality import face_sharpness

    try:
        fps = float(meta.get("fps") or 0.0)
    except (TypeError, ValueError):
        fps = 0.0
    event_id = str(meta.get("event_id") or "")
    camera_id = str(meta.get("_camera") or meta.get("camera_id") or "")
    out: list[dict] = []
    for idx, path in enumerate(rutas):
        img = cv2.imread(path)
        if img is None:
            continue
        try:
            caras = list(analyze_fn(img) or [])
        except Exception:  # noqa: BLE001 — un frame ilegible no aborta el clip
            continue
        for det in caras:
            bbox = _bbox(det)
            if bbox is None:
                continue
            try:
                nitidez = float(face_sharpness(img, _objeto_bbox(det)))
            except Exception:  # noqa: BLE001
                nitidez = None
            out.append({
                "event_id": event_id,
                "camera_id": camera_id,
                "frame_idx": idx,
                "ts": (idx / fps) if fps > 0 else float(idx),
                "bbox": bbox,
                "det_score": _det_score(det),
                "sharpness": nitidez,
            })
    return out


def dummy_analyze(_img) -> list:
    """Analizador de pruebas: no ve caras (no carga modelos)."""
    return []


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------


def _mediana(valores: list[float]) -> float | None:
    vals = [float(v) for v in valores if v is not None]
    return round(float(statistics.median(vals)), 1) if vals else None


def _resumen_camara(pases: list[dict], publicados: set[str]) -> dict:
    comp = comparar(pases, publicados)
    return {
        "camera_id": pases[0].get("camera_id") if pases else "",
        **comp,
        "lado_max_mediana": _mediana([p.get("lado_max") for p in pases]),
        "nitidez_mediana": _mediana([p.get("nitidez") for p in pases]),
        "frames_con_cara_mediana": _mediana([p.get("frames_con_cara") for p in pases]),
    }


def construir_reporte(ruta: str, local_id: str, *, analyze_fn=None,
                      max_gap_s: float = 1.5, iou_min: float = 0.3,
                      since=None, until=None, generation: str | None = None,
                      camera: str | None = None) -> dict:
    """Ejecuta el oráculo y devuelve el informe completo (dict)."""
    metas = cargar_sidecars(ruta, local_id, since=since, until=until,
                            generation=generation, camera=camera)
    publicados = cargar_publicados(ruta, local_id, since=since, until=until,
                                   generation=generation, camera=camera)
    detecciones: list[dict] = []
    pases_sidecar: list[dict] = []
    clips = len(metas)
    clips_con_frames = 0
    clips_degradados = 0
    clips_con_cara = 0

    for meta in metas:
        tiene_cara = "face" in (meta.get("reasons") or [])
        if tiene_cara:
            clips_con_cara += 1
        rutas = rutas_frames(meta, ruta) if analyze_fn is not None else []
        if analyze_fn is not None and rutas:
            clips_con_frames += 1
            detecciones.extend(analizar_clip(meta, rutas, analyze_fn))
        else:
            clips_degradados += 1
            if tiene_cara:
                # Modo solo sidecar: un clip con cara = un pase estimado.
                pases_sidecar.append({
                    "event_id": str(meta.get("event_id") or ""),
                    "camera_id": str(meta.get("_camera") or ""),
                    "inicio_ts": round(float(meta.get("created") or 0.0), 3),
                    "fin_ts": None,
                    "n_detecciones": None,
                    "frames_con_cara": None,
                    "lado_max": None,
                    "nitidez": None,
                    "det_score_max": None,
                    "bbox": None,
                    "origen": "sidecar",
                })

    if clips_con_frames == 0:
        modo = "solo_sidecar"
    elif clips_degradados:
        modo = "mixto"
    else:
        modo = "deteccion"

    pases = pases_sidecar if modo == "solo_sidecar" else agrupar_pases(
        detecciones, iou_min=iou_min, max_gap_s=max_gap_s)
    if modo == "mixto":
        pases = pases + pases_sidecar

    por_cam: dict[str, list[dict]] = {}
    for p in pases:
        por_cam.setdefault(str(p.get("camera_id") or ""), []).append(p)
    camaras = [_resumen_camara(ps, publicados)
               for _, ps in sorted(por_cam.items())]
    total = comparar(pases, publicados)
    total.update({
        "lado_max_mediana": _mediana([p.get("lado_max") for p in pases]),
        "nitidez_mediana": _mediana([p.get("nitidez") for p in pases]),
        "frames_con_cara_mediana": _mediana([p.get("frames_con_cara") for p in pases]),
    })
    return {
        "local_id": str(local_id),
        "modo": modo,
        "clips": clips,
        "clips_con_frames": clips_con_frames,
        "clips_degradados": clips_degradados,
        "clips_con_cara": clips_con_cara,
        "max_gap_s": max_gap_s,
        "iou_min": iou_min,
        "total": total,
        "camaras": camaras,
        "pases": pases,
    }


def imprimir(rep: dict) -> None:
    print(f"== Oráculo de pases — local {rep.get('local_id')} ==")
    print(f"modo={rep.get('modo')}  clips={rep.get('clips')} "
          f"con_frames={rep.get('clips_con_frames')} "
          f"degradados={rep.get('clips_degradados')} "
          f"con_cara={rep.get('clips_con_cara')}")
    if rep.get("modo") == "solo_sidecar" and rep.get("clips"):
        print("AVISO: no hay frames usables en los sidecars; los pases son una "
              "ESTIMACIÓN (un clip con cara = un pase). No se ejecutó el detector.")
    elif rep.get("modo") == "mixto":
        print(f"AVISO: {rep.get('clips_degradados')} clip(s) sin frames usables; "
              "se estiman por sidecar y el resto se detecta con el analizador.")
    cab = ["Cámara", "pases", "publicados", "recall", "lado_max_p50",
           "nitidez_p50", "frames_p50"]
    filas = []
    for c in rep.get("camaras") or []:
        filas.append([c["camera_id"], c["pases"], c["pases_publicados"],
                      c["recall_pases"], c["lado_max_mediana"],
                      c["nitidez_mediana"], c["frames_con_cara_mediana"]])
    t = rep.get("total") or {}
    filas.append(["TOTAL", t.get("pases"), t.get("pases_publicados"),
                  t.get("recall_pases"), t.get("lado_max_mediana"),
                  t.get("nitidez_mediana"), t.get("frames_con_cara_mediana")])
    print()
    celdas = [[str(x) for x in cab]]
    celdas += [[("—" if v is None else str(v)) for v in fila] for fila in filas]
    anchos = [max(len(f[i]) for f in celdas) for i in range(len(cab))]
    for i, fila in enumerate(celdas):
        print("  ".join(c.ljust(anchos[j]) for j, c in enumerate(fila)))
        if i == 0:
            print("  ".join("-" * a for a in anchos))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ruta", default=".", help="raíz del proyecto (default '.')")
    ap.add_argument("--local-id", default="1", help="instancia local (default 1)")
    ap.add_argument("--analyze", choices=("none", "auto"), default="auto",
                    help="none: solo sidecar; auto: detector real (default)")
    ap.add_argument("--dummy", action="store_true",
                    help="analizador sin modelos (no ve caras), para pruebas")
    ap.add_argument("--max-gap-s", type=float, default=1.5,
                    help="hueco temporal máximo entre frames del mismo pase")
    ap.add_argument("--iou-min", type=float, default=0.3,
                    help="IoU mínimo para continuar un pase")
    ap.add_argument("--since", default=None,
                    help="inicio de la ventana (ISO, epoch, -6h, hoy)")
    ap.add_argument("--until", default=None,
                    help="fin de la ventana (ISO, epoch; vacío = ahora)")
    ap.add_argument("--generation", default=None,
                    help="filtra clips/publicados por generación del runner")
    ap.add_argument("--camera", default=None,
                    help="filtra por cámara (una o varias separadas por coma)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    args = ap.parse_args(_normalizar_since(argv))

    analyze_fn = None
    if args.analyze == "auto" and not args.dummy:
        from motor.core.model import analyze

        def analyze_fn(img):  # noqa: E306 — detector real, carga perezosa
            return analyze(img, det_size=(1280, 1280), min_score=0.35)
    elif args.dummy:
        analyze_fn = dummy_analyze

    rep = construir_reporte(args.ruta, args.local_id, analyze_fn=analyze_fn,
                            max_gap_s=args.max_gap_s, iou_min=args.iou_min,
                            since=args.since, until=args.until,
                            generation=args.generation, camera=args.camera)
    rep["ventana"] = {
        "since": _v.parse_instante(args.since),
        "until": _v.parse_instante(args.until),
        "generation": args.generation,
        "camera": args.camera,
    }
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        imprimir(rep)
    return 0


def _normalizar_since(argv: list[str] | None) -> list[str]:
    """Convierte `--since -6h` en `--since=-6h` (argparse lo toma por opción)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for i, arg in enumerate(args[:-1]):
        if arg not in ("--since", "--until"):
            continue
        valor = args[i + 1]
        try:
            float(valor)
            continue
        except ValueError:
            pass
        if valor.startswith("-"):
            args[i] = arg + "=" + valor
            del args[i + 1]
            break
    return args


if __name__ == "__main__":
    sys.exit(main())
