"""Oráculo independiente de pases a partir de los segmentos de evidencia.

No usa `rf-stream`: recorre los segmentos MJPG del anillo, detecta caras con el
mismo modelo InsightFace y agrupa detecciones en **pases de referencia**.

Optimización clave: solo se invoca el detector cuando hay movimiento en el
fotograma (diferencia con el anterior). El chequeo de movimiento cuesta ~ms y
evita analizar horas de imagen estática. Cada segmento deja una caché
`<nombre>.dets.json` para que el proceso sea **resumible**: reiniciar el oráculo
no repite trabajo.

El agrupado en pases y el criterio de "cara utilizable" son funciones puras y
están cubiertos por tests sin cámara ni modelo.
"""
from __future__ import annotations

import json
import os
import time

from .config import CampaniaConfig
from .segments import list_segments, read_manifest, write_json_atomic

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None  # type: ignore


# ---------------------------------------------------------------------------
# Criterios puros
# ---------------------------------------------------------------------------


def face_side_px(bbox) -> float:
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return max(0.0, x2 - x1, y2 - y1)


def cara_utilizable(face: dict, *, min_det: float, min_side: float,
                    min_faceness: float) -> bool:
    """Cara que un pase humano debe registrar: visible y con píxeles suficientes.

    Coherente con el criterio acordado: se exige cara (no nuca/oclusión) con
    tamaño mínimo y confianza de detección. La faceness (norma del embedding)
    separa nucas de caras frontales/oblicuas.
    """
    try:
        det = float(face.get("det_score") or 0.0)
    except (TypeError, ValueError):
        det = 0.0
    lado = face_side_px(face.get("bbox") or (0, 0, 0, 0))
    fac = face.get("faceness")
    fac_ok = True if fac is None else float(fac) >= float(min_faceness)
    return det >= float(min_det) and lado >= float(min_side) and fac_ok


def _iou(a, b) -> float:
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
    return float(inter / union) if union > 0 else 0.0


def _center(bbox) -> tuple[float, float]:
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


def _asocia(prev_bbox, cur_bbox, *, iou_min: float,
            dist_factor: float = 2.5) -> bool:
    """¿Son el mismo pase? IoU alto O centro cerca en relación al tamaño.

    A 3 fps y con detección por movimiento, una persona que camina puede no
    solapar su bbox entre muestras (IoU 0). Asociar solo por IoU fragmentaba un
    único pase en decenas de pases de un fotograma (visto en cam 19).
    """
    if _iou(prev_bbox, cur_bbox) >= iou_min:
        return True
    pcx, pcy = _center(prev_bbox)
    ccx, ccy = _center(cur_bbox)
    dist = ((ccx - pcx) ** 2 + (ccy - pcy) ** 2) ** 0.5
    lado = max(face_side_px(prev_bbox), face_side_px(cur_bbox), 1.0)
    return dist <= dist_factor * lado


def group_pases(detecciones: list[dict], *, iou_min: float = 0.3,
                max_gap_s: float = 1.5, dist_factor: float = 2.5) -> list[dict]:
    """Agrupa detecciones consecutivas en pases.

    Criterio: continuidad temporal (`max_gap_s`) + mismo objeto (IoU >= `iou_min`
    **o** centro a menos de `dist_factor` veces el lado de la cara). El segundo
    criterio evita fragmentar un pase cuando la persona se mueve rápido y las
    cajas no se solapan entre muestras.
    """
    validas = []
    for d in detecciones or []:
        bbox = d.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        validas.append({
            "ts": float(d.get("ts") or 0.0),
            "bbox": tuple(float(v) for v in bbox),
            "det_score": float(d.get("det_score") or 0.0),
            "faceness": d.get("faceness"),
            "side_px": float(d.get("side_px") or face_side_px(bbox)),
            "usable": bool(d.get("usable")),
        })
    validas.sort(key=lambda d: d["ts"])
    abiertos: list[dict] = []
    for d in validas:
        mejor = None
        mejor_clave = None
        for p in abiertos:
            if d["ts"] - p["_last_ts"] > max_gap_s:
                continue
            iou = _iou(d["bbox"], p["_last_bbox"])
            if iou >= iou_min:
                clave = (1, iou)
            else:
                pcx, pcy = _center(p["_last_bbox"])
                ccx, ccy = _center(d["bbox"])
                dist = ((ccx - pcx) ** 2 + (ccy - pcy) ** 2) ** 0.5
                lado = max(face_side_px(p["_last_bbox"]),
                           face_side_px(d["bbox"]), 1.0)
                if dist > dist_factor * lado:
                    continue
                clave = (0, -dist)  # mismo objeto por cercanía; el más cercano gana
            if mejor_clave is None or clave > mejor_clave:
                mejor_clave, mejor = clave, p
        if mejor is not None:
            mejor["dets"].append(d)
            mejor["_last_bbox"] = d["bbox"]
            mejor["_last_ts"] = d["ts"]
        else:
            abiertos.append({"_last_bbox": d["bbox"], "_last_ts": d["ts"],
                             "dets": [d]})
    pases = []
    for p in abiertos:
        dets = p["dets"]
        usables = [d for d in dets if d["usable"]]
        mejor = max(dets, key=lambda d: (d["side_px"], d["det_score"]))
        pases.append({
            "ts_ini": round(min(d["ts"] for d in dets), 3),
            "ts_fin": round(max(d["ts"] for d in dets), 3),
            "n_frames": len(dets),
            "n_usables": len(usables),
            "usable": bool(usables),
            "side_max": round(max(d["side_px"] for d in dets), 1),
            "det_max": round(max(d["det_score"] for d in dets), 3),
            "mejor_bbox": [round(float(v), 1) for v in mejor["bbox"]],
            "points": [[round(float(d["ts"]), 3),
                        round(_center(d["bbox"])[0], 1),
                        round(_center(d["bbox"])[1], 1)] for d in dets],
        })
    pases.sort(key=lambda p: p["ts_ini"])
    return pases


def motion_energy(prev_gray, gray, *, step: int = 2, threshold: int = 18) -> float:
    """Fracción de píxeles que cambian entre dos fotogramas (muestreado)."""
    if prev_gray is None or gray is None or cv2 is None:
        return 1.0
    a = prev_gray[::step, ::step]
    b = gray[::step, ::step]
    if a.shape != b.shape:
        return 1.0
    diff = cv2.absdiff(a, b)
    return float((diff > threshold).mean())


# ---------------------------------------------------------------------------
# Análisis de segmentos (con caché resumible)
# ---------------------------------------------------------------------------


def dets_cache_path(avi_path: str) -> str:
    return avi_path[:-4] + ".dets.json" if avi_path.endswith(".avi") else avi_path + ".dets.json"


def default_analyzer(img, det_size):
    from motor.core.model import analyze  # import perezoso: sin modelo no hay coste
    return analyze(img, det_size=(int(det_size), int(det_size)), min_score=0.35)


def analyze_segment(avi: str, meta: dict, analyzer, cfg: CampaniaConfig) -> dict:
    """Analiza un segmento y devuelve detecciones + estadísticas."""
    if cv2 is None:  # pragma: no cover
        return {"detecciones": [], "frames": 0, "analizados": 0}
    recv = meta.get("recv_ts") or []
    start = float(meta.get("start_ts") or 0.0)
    fps = float(meta.get("fps_target") or cfg.fps or 1.0)
    cap = cv2.VideoCapture(avi)
    detecciones: list[dict] = []
    frames = 0
    analizados = 0
    prev_gray = None
    try:
        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            ts = float(recv[frames]) if frames < len(recv) else start + frames / max(fps, 1e-6)
            frames += 1
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            energia = motion_energy(prev_gray, gray)
            prev_gray = gray
            if energia < float(cfg.motion_min):
                continue
            alto, ancho = frame.shape[:2]
            det_size = (cfg.oracle_det_size_large
                        if max(alto, ancho) > cfg.oracle_large_side
                        else cfg.oracle_det_size)
            try:
                caras = analyzer(frame, det_size)
            except Exception:  # pragma: no cover - modelo puntual
                continue
            analizados += 1
            for c in caras:
                bbox = [float(v) for v in c.bbox]
                fac = getattr(c, "emb_norm", None)
                face = {
                    "ts": ts,
                    "bbox": bbox,
                    "det_score": float(getattr(c, "det_score", 0.0)),
                    "side_px": face_side_px(bbox),
                    "faceness": (None if fac is None else float(fac)),
                    "yaw": float(getattr(c, "yaw", 0.0)),
                }
                face["usable"] = cara_utilizable(
                    face, min_det=cfg.oracle_min_det,
                    min_side=cfg.oracle_min_side_px,
                    min_faceness=cfg.oracle_min_faceness)
                detecciones.append(face)
    finally:
        cap.release()
    return {
        "v": 1,
        "camera_id": str(meta.get("camera_id") or ""),
        "frames": frames,
        "analizados": analizados,
        "detecciones": detecciones,
    }


def build(cfg: CampaniaConfig, *, analyzer=None, force: bool = False,
          max_segments: int = 0, camera: str | None = None) -> dict:
    """Analiza segmentos pendientes. Resumible: usa caché `.dets.json`."""
    analyzer = analyzer or default_analyzer
    procesados = 0
    saltados = 0
    nuevos_dets = 0
    for s in list_segments(os.path.join(cfg.data_dir, "ring"), camera):
        cache = dets_cache_path(s["avi"])
        if not force and os.path.isfile(cache):
            saltados += 1
            continue
        meta = read_manifest(s["json"]) or {}
        try:
            res = analyze_segment(s["avi"], meta, analyzer, cfg)
        except Exception as exc:  # pragma: no cover
            res = {"error": str(exc)[:160], "detecciones": []}
        try:
            write_json_atomic(cache, res)
        except OSError:
            pass
        procesados += 1
        nuevos_dets += len(res.get("detecciones") or [])
        if max_segments and procesados >= max_segments:
            break
    return {"segmentos_procesados": procesados, "segmentos_en_cache": saltados,
            "detecciones": nuevos_dets}


def pases(cfg: CampaniaConfig, camera: str | None = None) -> dict:
    """Construye los pases por cámara a partir de las cachés de detecciones.

    La cobertura que se publica es la **analizada**: solo se declaran cubiertos
    los intervalos cuyos segmentos tienen caché de detecciones válida. Así un
    segmento todavía pendiente no se contabiliza como "sin caras" ni oculta
    pases perdidos (ver `segments.analyzed_coverage`).
    """
    ring = os.path.join(cfg.data_dir, "ring")
    out: dict[str, list[dict]] = {}
    stats: dict[str, dict] = {}
    dims: dict[str, tuple[int, int]] = {}
    analizados: dict[str, list[dict]] = {}
    conteo: dict[str, dict] = {}
    for s in list_segments(ring, camera):
        cam = str(s["camera_id"])
        cnt = conteo.setdefault(cam, {"grabados": 0, "analizados": 0,
                                      "pendientes": 0, "error": 0})
        cnt["grabados"] += 1
        cache = dets_cache_path(s["avi"])
        if not os.path.isfile(cache):
            cnt["pendientes"] += 1
            continue
        meta = read_manifest(s["json"]) or {}
        try:
            w = int(meta.get("width") or 0)
            h = int(meta.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        if w and h:
            dims[cam] = (max(w, dims.get(cam, (0, 0))[0]),
                         max(h, dims.get(cam, (0, 0))[1]))
        try:
            with open(cache, encoding="utf-8") as fh:
                res = json.load(fh)
        except (OSError, json.JSONDecodeError):
            cnt["error"] += 1
            continue
        if res.get("error"):
            cnt["error"] += 1
            continue
        cnt["analizados"] += 1
        analizados.setdefault(cam, []).append(s)
        out.setdefault(cam, [])
        st = stats.setdefault(cam, {"segmentos": 0, "frames": 0, "analizados": 0})
        st["segmentos"] += 1
        st["frames"] += int(res.get("frames") or 0)
        st["analizados"] += int(res.get("analizados") or 0)
        out[cam].extend(res.get("detecciones") or [])
    resumen: dict[str, dict] = {}
    from .segments import analyzed_coverage
    cobertura = analyzed_coverage(
        list_segments(ring, camera), lambda s: dets_cache_path(s["avi"]))
    for cam, dets in out.items():
        p = group_pases(dets, iou_min=cfg.pase_iou_min,
                        max_gap_s=cfg.pase_max_gap_s,
                        dist_factor=cfg.pase_dist_factor)
        w, h = dims.get(cam, (0, 0))
        resumen[cam] = {
            "stats": stats.get(cam, {}),
            "frame_size": [w, h],
            "coverage": [[round(a, 3), round(b, 3)]
                         for a, b in cobertura.get(cam, [])],
            "segmentos": dict(conteo.get(cam, {})),
            "n_detecciones": len(dets),
            "pases": p,
            "pases_total": len(p),
            "pases_usables": sum(1 for x in p if x["usable"]),
        }
    # Cámaras con segmentos pero ninguna detección analizada también deben
    # aparecer (con 0 pases) para que el informe no las omita.
    for cam, cnt in conteo.items():
        if cam not in resumen:
            resumen[cam] = {
                "stats": stats.get(cam, {"segmentos": 0, "frames": 0,
                                         "analizados": 0}),
                "frame_size": list(dims.get(cam, (0, 0))),
                "coverage": [[round(a, 3), round(b, 3)]
                             for a, b in cobertura.get(cam, [])],
                "segmentos": dict(cnt),
                "n_detecciones": 0,
                "pases": [],
                "pases_total": 0,
                "pases_usables": 0,
            }
    data = {
        "v": 1,
        "generated_at": time.time(),
        "criterios": {
            "min_det": cfg.oracle_min_det,
            "min_side_px": cfg.oracle_min_side_px,
            "min_faceness": cfg.oracle_min_faceness,
            "pase_iou_min": cfg.pase_iou_min,
            "pase_max_gap_s": cfg.pase_max_gap_s,
            "pase_dist_factor": cfg.pase_dist_factor,
            "motion_min": cfg.motion_min,
        },
        "cameras": resumen,
    }
    try:
        os.makedirs(cfg.data_dir, exist_ok=True)
        write_json_atomic(os.path.join(cfg.data_dir, "pases.json"), data)
    except OSError:
        pass
    return data
