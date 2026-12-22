#!/usr/bin/env python3
"""RF V4.9 C05 — auditoría INDEPENDIENTE de cobertura real de caras.

Herramienta de SOLO LECTURA. A diferencia de `objetivo_cobertura` (que solo
evalúa un banco etiquetado ya existente), esta herramienta **mira el material
real** (clips/grabaciones de evidencia) con un detector independiente del gate
de eventos de producción, incluida la búsqueda multiescala de caras pequeñas:

  1. muestrea ventanas/frames de los clips reales (dinámicamente);
  2. detecta caras con el detector del sistema + búsqueda multiescala;
  3. agrupa detecciones visibles en PASES (incluidos los que NO generaron
     evento);
  4. compara cada pase con eventos/evidencias publicadas;
  5. clasifica pérdidas por motivo (sin_evento, sin_evidencia, ...);
  6. exporta un banco de anotación HUMANA (JSONL con referencias y cajas
     candidatas) SIN copiar datos reales a desarrollo.

Nunca inventa porcentajes: mientras no exista anotación humana válida
(`anotado_por_humano=true` y rostro_px/nitidez reales), el informe declara
``cobertura_medida=False`` con el motivo.

Uso:
    python3 -m motor.audit.cobertura_real --ruta . --local-id 1 --json
    python3 -m motor.audit.cobertura_real --clips /ruta/clips \\
        --eventos /ruta/eventos.jsonl --salida banco.jsonl --generacion g1
    python3 -m motor.audit.cobertura_real --auditar-pasos pasos.jsonl \\
        --eventos eventos.jsonl --salida banco.jsonl --json
    python3 -m motor.audit.cobertura_real --comparar antes.json despues.json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from collections import defaultdict

VIDEO_EXT = (".mp4", ".mkv", ".avi", ".ts", ".mov", ".mjpeg", ".webm")


def cargar_jsonl(path: str) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(d, dict):
                    out.append(d)
    except OSError:
        return []
    return out


# ---------------------------------------------------------------------------
# Detección independiente (incluye multiescala de caras pequeñas)
# ---------------------------------------------------------------------------

def _detector_multiescala(img, detector_fn=None):
    """Detecta caras con el modelo + mosaicos solapados (caras pequeñas).

    Devuelve una lista de dicts ``{bbox, det_score, face_px}``. ``detector_fn``
    es inyectable (tests/cableado); por defecto usa el detector REAL.
    """
    if detector_fn is None:
        def detector_fn(crop):
            try:
                from motor.core.model import analyze
                return analyze(crop, det_size=(640, 640), min_score=0.3)
            except Exception:  # noqa: BLE001
                return []
    faces = []
    base = list(detector_fn(img) or [])
    for f in base:
        faces.append(f)
    tiles_used = 0
    try:
        from motor.core.multiscale_detector import (MultiscaleConfig,
                                                    run_tiled_detection)
        cfg = MultiscaleConfig()
        got, tiles_used, _calls, _dup = run_tiled_detection(
            img, detector_fn, cfg)
        faces = list(got or []) + faces
    except Exception:  # noqa: BLE001
        pass
    out = []
    seen = set()
    for f in faces:
        bbox = getattr(f, "bbox", None)
        if bbox is None and isinstance(f, dict):
            bbox = f.get("bbox")
        if bbox is None or len(bbox) < 4:
            continue
        bbox = tuple(float(v) for v in bbox[:4])
        x1, y1, x2, y2 = bbox
        side = max(abs(x2 - x1), abs(y2 - y1))
        key = (round(x1 / 8), round(y1 / 8), round(x2 / 8), round(y2 / 8))
        if key in seen:
            continue
        seen.add(key)
        score = getattr(f, "det_score", None)
        if score is None and isinstance(f, dict):
            score = f.get("det_score")
        out.append({"bbox": list(bbox), "det_score": float(score or 0.0),
                    "face_px": float(side)})
    return out, tiles_used


def nitidez_de_cara(img, bbox) -> str:
    try:
        import cv2
        x1, y1, x2, y2 = (int(round(float(v))) for v in bbox)
        h, w = img.shape[:2]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 <= x1 or y2 <= y1:
            return "desconocida"
        crop = img[y1:y2, x1:x2]
        gray = (cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                if crop.ndim == 3 else crop)
        v = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        return "nitida" if v >= 120.0 else "borrosa"
    except Exception:  # noqa: BLE001
        return "desconocida"


def agrupar_en_pases(observaciones: list[dict], *, gap_s: float = 1.5,
                     iou_min: float = 0.1) -> list[dict]:
    """Agrupa detecciones en pases (tracking simple por tiempo+proximidad).

    Cada observación: ``{camera_id, ts, bbox, face_px, nitidez, ...}``.
    Un pase agrupa detecciones del mismo ``camera_id`` con hueco <= ``gap_s``.
    """
    from motor.core.hq_history import _iou
    by_cam: dict = defaultdict(list)
    for o in observaciones:
        if o.get("ts") is None:
            continue
        by_cam[str(o.get("camera_id") or "")].append(o)
    pases = []
    for cam, obs in by_cam.items():
        obs.sort(key=lambda d: float(d.get("ts", 0.0)))
        activos: list[dict] = []
        for o in obs:
            ts = float(o.get("ts", 0.0))
            bbox = o.get("bbox") or [0, 0, 0, 0]
            best = None
            for p in activos:
                if ts - float(p["last_ts"]) > gap_s:
                    continue
                iou = _iou(bbox, p["last_bbox"])
                if iou >= iou_min:
                    best = p
                    break
            if best is None:
                best = {
                    "id": f"pase-{cam}-{len(pases) + 1}",
                    "camera_id": cam, "first_ts": ts, "last_ts": ts,
                    "last_bbox": bbox, "frames": [], "mejor": None,
                    "generacion": o.get("generacion", ""),
                    "local_id": o.get("local_id"),
                }
                pases.append(best)
                activos.append(best)
            best["last_ts"] = ts
            best["last_bbox"] = bbox
            best["frames"].append(o)
            if (best["mejor"] is None
                    or float(o.get("face_px", 0)) > float(
                        best["mejor"].get("face_px", 0))):
                best["mejor"] = o
    # Limpiar campos internos y consolidar.
    out = []
    for p in pases:
        mejor = p["mejor"] or {}
        out.append({
            "id": p["id"], "camera_id": p["camera_id"],
            "local_id": p.get("local_id"),
            "first_ts": p["first_ts"], "last_ts": p["last_ts"],
            "frames": len(p["frames"]),
            "bbox": mejor.get("bbox"),
            "rostro_px": mejor.get("face_px"),
            "nitidez": mejor.get("nitidez", "desconocida"),
            "generacion": p.get("generacion", ""),
            "clip_ref": mejor.get("clip_ref"),
            "frame_ref": mejor.get("frame_ref"),
            "detectado": True,
        })
    return out


def muestrear_clips(clips_dir: str, *, camera_id_default: str = "",
                    fps_muestreo: float = 1.0, max_frames: int = 400,
                    detector_fn=None, local_id=1,
                    generacion: str = "") -> list[dict]:
    """Muestrea clips reales (solo lectura) y detecta caras visibles.

    No copia el material: solo devuelve referencias (ruta, ts, bbox).
    """
    if not clips_dir or not os.path.isdir(clips_dir):
        return []
    try:
        import cv2
    except Exception:  # noqa: BLE001
        return []
    files = []
    for ext in VIDEO_EXT:
        files.extend(glob.glob(os.path.join(clips_dir, "**", f"*{ext}"),
                               recursive=True))
    obs: list[dict] = []
    frames_read = 0
    for path in sorted(files):
        if frames_read >= int(max_frames):
            break
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            continue
        try:
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 25.0
            step = max(1, int(round(fps / max(0.1, float(fps_muestreo)))))
            idx = 0
            while frames_read < int(max_frames):
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                if idx % step == 0:
                    frames_read += 1
                    ts = None
                    try:
                        ts = float(cap.get(cv2.CAP_PROP_POS_MSEC)) / 1000.0
                    except Exception:  # noqa: BLE001
                        ts = None
                    faces, _tiles = _detector_multiescala(frame, detector_fn)
                    for f in faces:
                        f2 = dict(f)
                        f2.update({
                            "camera_id": camera_id_default,
                            "local_id": int(local_id),
                            "ts": ts, "clip_ref": path,
                            "frame_ref": idx,
                            "nitidez": nitidez_de_cara(frame, f["bbox"]),
                            "generacion": generacion,
                        })
                        obs.append(f2)
                idx += 1
        finally:
            cap.release()
    return obs


# ---------------------------------------------------------------------------
# Comparación pase ↔ evento/evidencia (INCLUYE pasos sin evento)
# ---------------------------------------------------------------------------

def clasificar_cobertura(pases: list[dict], eventos: list[dict], *,
                         tol_s: float = 3.0) -> dict:
    """Compara pases observados con eventos publicados.

    **Incluye explícitamente los pases que NO generaron evento** (nunca los
    excluye) y clasifica cada pérdida por motivo.
    """
    por_cam_ev: dict = defaultdict(list)
    for e in eventos or []:
        por_cam_ev[str(e.get("camera_id") or "")].append(e)
    perdidas: dict = defaultdict(int)
    con_evento = 0
    sin_evento = 0
    con_evidencia = 0
    cubiertos = 0
    detalle = []
    for p in pases or []:
        cam = str(p.get("camera_id") or "")
        t = p.get("first_ts")
        match = None
        if t is not None:
            for e in por_cam_ev.get(cam, []):
                te = e.get("ts")
                if te is None:
                    continue
                try:
                    if abs(float(te) - float(t)) <= float(tol_s):
                        match = e
                        break
                except (TypeError, ValueError):
                    continue
        if match is None:
            sin_evento += 1
            motivo = "sin_evento"
            perdidas[motivo] += 1
            estado = "sin_evento"
        else:
            con_evento += 1
            evid = bool(match.get("evidencia"))
            if evid:
                con_evidencia += 1
                cubiertos += 1
                estado = "cubierto"
            else:
                motivo = str(
                    match.get("evidencia_perdida_motivo") or "sin_evidencia")
                perdidas[motivo] += 1
                estado = "sin_evidencia"
        d = dict(p)
        d["estado"] = estado
        d["evento_id"] = (match.get("event_id") if match else None)
        d["genero_evento"] = match is not None
        d["evidencia"] = bool(match.get("evidencia")) if match else False
        d["evidencia_perdida_motivo"] = (
            "" if estado == "cubierto" else estado)
        d["identidad"] = (match.get("identidad") if match else None)
        d["duplicado"] = (match.get("duplicado") if match else None)
        d["fusion_incorrecta"] = (match.get("fusion_incorrecta")
                                  if match else None)
        detalle.append(d)
    por_gen: dict = defaultdict(lambda: {"pases": 0, "con_evento": 0,
                                         "sin_evento": 0, "con_evidencia": 0})
    for d in detalle:
        g = str(d.get("generacion") or "")
        por_gen[g]["pases"] += 1
        if d.get("genero_evento"):
            por_gen[g]["con_evento"] += 1
        else:
            por_gen[g]["sin_evento"] += 1
        if d.get("evidencia"):
            por_gen[g]["con_evidencia"] += 1
    return {
        "pases_observados": len(detalle),
        "pases_con_evento": con_evento,
        "pases_sin_evento": sin_evento,
        "pases_con_evidencia": con_evidencia,
        "cubiertos": cubiertos,
        "perdidas_por_motivo": dict(perdidas),
        "incluye_pasos_sin_evento": True,
        "por_generacion": dict(por_gen),
        "detalle": detalle,
    }


def exportar_banco_anotacion(pases_clasificados: list[dict], path: str) -> str:
    """Exporta banco JSONL para anotación HUMANA (referencias, sin copiar datos)."""
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for p in pases_clasificados or []:
            fila = {
                "id": p.get("id"),
                "camera_id": p.get("camera_id"),
                "local_id": p.get("local_id", 1),
                "ts": p.get("first_ts"),
                "generacion": p.get("generacion", ""),
                "clip_ref": p.get("clip_ref"),
                "frame_ref": p.get("frame_ref"),
                "bbox_candidata": p.get("bbox"),
                "rostro_px": p.get("rostro_px"),
                "nitidez": p.get("nitidez"),
                "detectado": bool(p.get("detectado")),
                "genero_evento": bool(p.get("genero_evento")),
                "evento_id": p.get("evento_id"),
                "evidencia": bool(p.get("evidencia")),
                "evidencia_perdida_motivo": p.get(
                    "evidencia_perdida_motivo", ""),
                "identidad": p.get("identidad"),
                "identidad_real": None,
                "duplicado": p.get("duplicado"),
                "fusion_incorrecta": p.get("fusion_incorrecta"),
                # La anotación humana debe rellenar esto (rostro_px real,
                # identidad_real, detectado confirmado).
                "anotado_por_humano": False,
            }
            fh.write(json.dumps(fila, ensure_ascii=False) + "\n")
    return path


def banco_tiene_etiquetas_humanas(path: str) -> bool:
    """¿El banco tiene anotación humana válida (todas las filas humanas)?"""
    filas = cargar_jsonl(path)
    if not filas:
        return False
    for f in filas:
        if not bool(f.get("anotado_por_humano")):
            return False
        if f.get("rostro_px") is None or not f.get("nitidez"):
            return False
        if f.get("detectado") is None:
            return False
    return True


def comparar_generaciones(antes: dict, despues: dict) -> dict:
    """Delta de cobertura/embudo entre dos generaciones (antes/después)."""
    def _g(d, k):
        try:
            return float(d.get(k, 0) or 0)
        except (TypeError, ValueError):
            return 0.0
    keys = ("pases_observados", "pases_con_evento", "pases_sin_evento",
            "pases_con_evidencia", "cubiertos")
    out = {}
    for k in keys:
        a, b = _g(antes, k), _g(despues, k)
        out[k] = {"antes": a, "despues": b, "delta": b - a}
    return out


def informe(ruta: str = ".", local_id=1, *, pases=None, eventos=None,
            generacion: str = "", banco_path: str | None = None) -> dict:
    """Informe completo (solo lectura). ``cobertura_medida`` solo si banco humano."""
    base = {
        "schema": "cobertura_real_v1",
        "local_id": local_id,
        "generacion": generacion,
        "solo_lectura": True,
        "cobertura_medida": False,
        "motivo": ("sin banco etiquetado humano válido: la cobertura/precision "
                   "real de caras NO esta medida; no se inventan porcentajes"),
    }
    if pases is not None:
        res = clasificar_cobertura(pases, eventos or [])
        base["observacion_independiente"] = {
            "pases_observados": res["pases_observados"],
            "pases_con_evento": res["pases_con_evento"],
            "pases_sin_evento": res["pases_sin_evento"],
            "pases_con_evidencia": res["pases_con_evidencia"],
            "cubiertos": res["cubiertos"],
            "perdidas_por_motivo": res["perdidas_por_motivo"],
            "incluye_pasos_sin_evento": True,
            "por_generacion": res["por_generacion"],
        }
    if banco_path and os.path.isfile(banco_path):
        if banco_tiene_etiquetas_humanas(banco_path):
            try:
                from motor.audit.objetivo_cobertura import (
                    cargar_banco, evaluar_banco)
                pasos = cargar_banco(banco_path)
                base["cobertura_medida"] = True
                base["motivo"] = ""
                base["banco"] = {"ruta": banco_path, "origen": "humano",
                                 "pasos": len(pasos),
                                 **evaluar_banco(pasos)}
            except Exception:  # noqa: BLE001
                pass
        else:
            base["motivo"] = ("banco sin anotación humana válida "
                              "(anotado_por_humano/rostro_px/nitidez): "
                              "cobertura NO medida")
    return base


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Auditoría independiente de cobertura real (solo lectura)")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--local-id", default=1)
    ap.add_argument("--clips", default=None)
    ap.add_argument("--eventos", default=None)
    ap.add_argument("--auditar-pasos", default=None)
    ap.add_argument("--salida", default=None)
    ap.add_argument("--generacion", default="")
    ap.add_argument("--camera-id", default="")
    ap.add_argument("--banco", default=None)
    ap.add_argument("--comparar", nargs=2, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.comparar:
        a = json.load(open(args.comparar[0], encoding="utf-8"))
        b = json.load(open(args.comparar[1], encoding="utf-8"))
        print(json.dumps(comparar_generaciones(a, b), ensure_ascii=False,
                         indent=2))
        return 0
    eventos = cargar_jsonl(args.eventos) if args.eventos else []
    pases = None
    if args.auditar_pasos:
        pases = cargar_jsonl(args.auditar_pasos)
    elif args.clips:
        obs = muestrear_clips(
            args.clips, camera_id_default=args.camera_id,
            local_id=args.local_id, generacion=args.generacion)
        pases = agrupar_en_pases(obs)
    rep = informe(args.ruta, args.local_id, pases=pases, eventos=eventos,
                  generacion=args.generacion, banco_path=args.banco)
    if pases is not None and args.salida:
        clas = clasificar_cobertura(pases, eventos)["detalle"]
        exportar_banco_anotacion(clas, args.salida)
        rep["banco_exportado"] = args.salida
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print("Cobertura medida:", rep["cobertura_medida"])
        obs = rep.get("observacion_independiente") or {}
        if obs:
            print("Pases observados:", obs.get("pases_observados"),
                  "sin_evento:", obs.get("pases_sin_evento"),
                  "perdidas:", obs.get("perdidas_por_motivo"))
        if not rep["cobertura_medida"]:
            print("Motivo:", rep["motivo"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
