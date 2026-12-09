"""Correlación de la referencia con lo que registró producción.

Entradas:
- `pases.json` (oráculo): pases por cámara con puntos `[ts, cx, cy]`.
- `db_snapshot.json` (`export_db.php`): avistamientos, estancias, fotos, líneas y
  cruces, todos con epochs.

Salidas: cada pase de referencia queda clasificado:

- `PASS`          → hay avistamiento de esa cámara que solapa en el tiempo.
- `FAIL`          → dentro de cobertura de evidencia no aparece avistamiento.
- `NO_EVALUABLE`  → el pase cae en un hueco de cobertura: no se puede afirmar.
- `SIN_CARA`      → pase detectado sin cara utilizable (fuera del denominador).

Para cruces: se calcula geométricamente si la trayectoria del pase atraviesa
cada segmento de línea (coordenadas canónicas del panel) y se compara con
`cruces_lineas` (`linea_id`, `ts`) clasificando igual.
"""
from __future__ import annotations

import json
import os
import time

from .config import CampaniaConfig


# ---------------------------------------------------------------------------
# Geometría de líneas (pura)
# ---------------------------------------------------------------------------


def _scale_line(line: dict, w: float, h: float,
                canvas: tuple[int, int]) -> tuple[float, float, float, float]:
    cw, ch = float(canvas[0]), float(canvas[1])
    sx = (w / cw) if cw else 1.0
    sy = (h / ch) if ch else 1.0
    return (float(line["x1"]) * sx, float(line["y1"]) * sy,
            float(line["x2"]) * sx, float(line["y2"]) * sy)


def _to_canvas(p, w: float, h: float, canvas: tuple[int, int]) -> tuple[float, float]:
    cw, ch = float(canvas[0]), float(canvas[1])
    sx = (cw / w) if w else 1.0
    sy = (ch / h) if h else 1.0
    return (float(p[0]) * sx, float(p[1]) * sy)


def _side(p, a, b) -> float:
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _t_param(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    denom = dx * dx + dy * dy
    if denom <= 1e-9:
        return -1.0
    return ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / denom


def _segment_len(a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    return (dx * dx + dy * dy) ** 0.5


def crossings_from_points(points, line: dict, frame_size, *,
                          canvas: tuple[int, int] = (750, 562),
                          margin_px: float = 10.0) -> list[dict]:
    """Cruces de un segmento por la trayectoria `[ts, x, y]` (en frame).

    Devuelve eventos en coordenadas del lienzo (como `cruces_lineas`), con
    dirección 1 = derecha→izquierda y 2 = izquierda→derecha (eje X del lienzo).
    """
    w, h = float(frame_size[0] or 0), float(frame_size[1] or 0)
    if w <= 0 or h <= 0 or len(points) < 2:
        return []
    ax, ay, bx, by = _scale_line(line, w, h, canvas)
    a, b = (ax, ay), (bx, by)
    largo = _segment_len(a, b)
    if largo <= 1e-6:
        return []
    margen_t = float(margin_px) / largo
    eventos: list[dict] = []
    pts = [(_to_canvas((p[1], p[2]), w, h, canvas), float(p[0])) for p in points]
    for (p_prev, ts_prev), (p_cur, ts_cur) in zip(pts, pts[1:]):
        s_prev = _side(p_prev, a, b)
        s_cur = _side(p_cur, a, b)
        if s_prev == 0.0 or s_cur == 0.0:
            continue
        if (s_prev > 0) == (s_cur > 0):
            continue
        # Interpolación del punto de corte con el segmento.
        denom = (s_prev - s_cur)
        if abs(denom) < 1e-12:
            continue
        f = s_prev / denom
        corte = (p_prev[0] + (p_cur[0] - p_prev[0]) * f,
                 p_prev[1] + (p_cur[1] - p_prev[1]) * f)
        t = _t_param(corte, a, b)
        if t < -margen_t or t > 1.0 + margen_t:
            continue
        ts = ts_prev + (ts_cur - ts_prev) * f
        direccion = 2 if (p_cur[0] - p_prev[0]) > 0 else 1
        eventos.append({
            "ts": round(ts, 3),
            "x": round(corte[0], 1),
            "y": round(corte[1], 1),
            "direccion": direccion,
            "linea_id": int(line.get("id") or 0),
        })
    return dedup_crossings(eventos)


def dedup_crossings(eventos: list[dict], min_seconds: float = 2.0) -> list[dict]:
    """Un paso por línea y ventana temporal (mismo criterio que el motor)."""
    out: list[dict] = []
    for e in sorted(eventos, key=lambda x: (x.get("linea_id"), x["ts"])):
        repetido = False
        for o in out[::-1]:
            if o.get("linea_id") != e.get("linea_id"):
                continue
            if e["ts"] - o["ts"] <= min_seconds:
                repetido = True
            break
        if not repetido:
            out.append(e)
    out.sort(key=lambda x: x["ts"])
    return out


# ---------------------------------------------------------------------------
# Correlación
# ---------------------------------------------------------------------------


def _overlap(a_ini: float, a_fin: float, b_ini: float, b_fin: float,
             window: float) -> bool:
    return (a_ini - window) <= b_fin and (b_ini - window) <= a_fin


def _in_coverage(ts: float, coverage: list) -> bool:
    for ini, fin in coverage or []:
        if float(ini) - 1.0 <= ts <= float(fin) + 1.0:
            return True
    return False


def evidencia_intervals(cam: str, avistamientos: list[dict],
                        estancias: list[dict]) -> list[tuple[float, float, dict]]:
    """Ventanas en las que producción registró un pase en `cam`.

    F4 (avistamientos) es la fuente preferente; mientras el stream aún no
    publica sidecars de avistamiento, la evidencia válida es la **estancia**
    (y sus fotos), que es lo que hoy escribe el clasificador. Se unen ambas
    para no marcar como perdido un pase que sí quedó registrado.
    """
    out: list[tuple[float, float, dict]] = []
    for a in avistamientos:
        if str(a.get("camara_id")) != cam or a.get("ts_ini") is None:
            continue
        ini = float(a["ts_ini"])
        fin = float(a.get("ts_fin") if a.get("ts_fin") is not None else ini)
        out.append((ini, max(ini, fin), {
            "id": a.get("id"), "persona_id": a.get("persona_id"),
            "estado": a.get("estado"), "fuente": "avistamiento"}))
    for e in estancias:
        if str(e.get("camara_id")) != cam or e.get("fecha_ini") is None:
            continue
        ini = float(e["fecha_ini"])
        fin = float(e.get("fecha_fin") if e.get("fecha_fin") is not None else ini)
        out.append((ini, max(ini, fin), {
            "id": e.get("id"), "persona_id": e.get("persona_id"),
            "estado": None, "fuente": "estancia"}))
    return out


def correlate_pases(cam_data: dict, avistamientos: list[dict],
                    cfg: CampaniaConfig, estancias: list[dict] | None = None,
                    eval_cutoff: float | None = None) -> dict:
    cam = str(cam_data.get("camera_id") or "")
    avis = evidencia_intervals(cam, avistamientos or [], estancias or [])
    coverage = cam_data.get("coverage") or []
    filas = []
    for p in cam_data.get("pases") or []:
        ini, fin = float(p["ts_ini"]), float(p["ts_fin"])
        fila = {
            "camara_id": cam,
            "ts_ini": ini,
            "ts_fin": fin,
            "usable": bool(p.get("usable")),
            "side_max": p.get("side_max"),
            "n_frames": p.get("n_frames"),
            "avistamientos": [],
            "personas": [],
        }
        for a_ini, a_fin, a in avis:
            if _overlap(ini, fin, a_ini, a_fin, cfg.match_window_s):
                fila["avistamientos"].append({
                    "id": a.get("id"),
                    "persona_id": a.get("persona_id"),
                    "estado": a.get("estado"),
                    "fuente": a.get("fuente"),
                })
        fila["personas"] = sorted({
            int(a["persona_id"]) for a in fila["avistamientos"]
            if a.get("persona_id") is not None})
        if not p.get("usable"):
            fila["status"] = "SIN_CARA"
        elif fila["avistamientos"]:
            fila["status"] = "PASS"
        elif not _in_coverage((ini + fin) / 2.0, coverage):
            fila["status"] = "NO_EVALUABLE"
        elif eval_cutoff is not None and fin > eval_cutoff:
            # La ingesta del clasificador va por detrás del snapshot de BD:
            # todavía no se puede afirmar que el pase se haya perdido.
            fila["status"] = "PENDIENTE"
        else:
            fila["status"] = "FAIL"
        filas.append(fila)
    return {
        "camera_id": cam,
        "frame_size": cam_data.get("frame_size"),
        "coverage": coverage,
        "pases": filas,
    }


def correlate_crossings(cam_data: dict, lineas: list[dict],
                        cruces: list[dict], cfg: CampaniaConfig) -> dict:
    cam = str(cam_data.get("camera_id") or "")
    frame_size = cam_data.get("frame_size") or [0, 0]
    propias = [l for l in lineas
               if str(l.get("camara_id")) == cam and not int(l.get("eliminada") or 0)]
    if not propias:
        return {"camera_id": cam, "lineas": [], "esperados": 0, "guardados": 0}
    # Eventos esperados a partir de las trayectorias de pases usables.
    esperados: list[dict] = []
    # Un cruce es corporal, no facial: se calcula sobre TODOS los pases con
    # trayectoria, aunque la cara no sea "utilizable" (SIN_CARA). Si no, se
    # marcarían como espurios cruces reales de personas de espaldas.
    for p in cam_data.get("pases") or []:
        pts = p.get("points") or []
        if len(pts) < 2:
            continue
        for l in propias:
            for ev in crossings_from_points(
                    pts, l, frame_size, canvas=cfg.crossing_canvas,
                    margin_px=cfg.crossing_margin_px):
                esperados.append(ev)
    esperados = dedup_crossings(esperados)
    guardados_cam = [c for c in cruces
                     if any(int(c.get("linea_id") or 0) == int(l.get("id") or 0)
                            for l in propias)]
    # Sin cobertura de referencia no se puede juzgar un cruce guardado: solo se
    # cuentan como espurios los que caen dentro de intervalos cubiertos.
    coverage = cam_data.get("coverage") or []
    if coverage:
        guardados_cam = [c for c in guardados_cam
                         if _in_coverage(float(c.get("ts") or 0), coverage)]
    resumen_lineas = []
    for l in propias:
        lid = int(l.get("id") or 0)
        esp = [e for e in esperados if e["linea_id"] == lid]
        g = sorted([c for c in guardados_cam if int(c.get("linea_id") or 0) == lid],
                   key=lambda c: float(c.get("ts") or 0))
        usados: set[int] = set()
        filas = []
        for e in esp:
            match = None
            for i, c in enumerate(g):
                if i in usados:
                    continue
                if abs(float(c.get("ts") or 0) - e["ts"]) <= cfg.crossing_window_s:
                    match = c
                    usados.add(i)
                    break
            filas.append({
                "ts_esperado": e["ts"],
                "direccion_esperada": e["direccion"],
                "status": "PASS" if match else "FAIL",
                "guardado_id": None if match is None else match.get("id"),
                "direccion_guardada": None if match is None else match.get("direccion"),
            })
        espurios = [c for i, c in enumerate(g) if i not in usados]
        resumen_lineas.append({
            "linea_id": lid,
            "esperados": len(esp),
            "guardados": len(g),
            "filas": filas,
            "espurios": [{"id": c.get("id"), "ts": c.get("ts")} for c in espurios],
        })
    return {
        "camera_id": cam,
        "lineas": resumen_lineas,
        "esperados": len(esperados),
        "guardados": len(guardados_cam),
        "perdidos": sum(1 for l in resumen_lineas
                        for f in l["filas"] if f["status"] == "FAIL"),
        "espurios": sum(len(l["espurios"]) for l in resumen_lineas),
    }


def evaluate(cfg: CampaniaConfig) -> dict:
    """Cruza oráculo + snapshot BD y devuelve el informe estructurado."""
    pases_path = os.path.join(cfg.data_dir, "pases.json")
    db_path = os.path.join(cfg.data_dir, "db_snapshot.json")
    try:
        with open(pases_path, encoding="utf-8") as fh:
            pases_doc = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": "falta pases.json (ejecuta oracle)"}
    try:
        with open(db_path, encoding="utf-8") as fh:
            db = json.load(fh)
    except (OSError, json.JSONDecodeError):
        db = {"avistamientos": [], "cruces": [], "lineas": []}

    avistamientos = db.get("avistamientos") or []
    cruces = db.get("cruces") or []
    lineas = db.get("lineas") or []

    snapshot_ts = float(db.get("generated_at") or 0.0)
    eval_cutoff = (snapshot_ts - float(cfg.eval_delay_s)) if snapshot_ts else None
    informe = {"ok": True, "generated_at": time.time(),
               "snapshot_ts": snapshot_ts, "eval_cutoff": eval_cutoff,
               "commit": _git_commit(cfg.root), "cameras": {}}
    for cam, cam_data in (pases_doc.get("cameras") or {}).items():
        cam_data = dict(cam_data)
        cam_data.setdefault("camera_id", cam)
        pases = correlate_pases(cam_data, avistamientos, cfg,
                                estancias=db.get("estancias") or [],
                                eval_cutoff=eval_cutoff)
        cross = correlate_crossings(cam_data, lineas, cruces, cfg)
        pasables = [p for p in pases["pases"] if p["status"] != "SIN_CARA"]
        agg = {
            "pases_totales": len(pases["pases"]),
            "pases_exigibles": len(pasables),
            "pass": sum(1 for p in pasables if p["status"] == "PASS"),
            "fail": sum(1 for p in pasables if p["status"] == "FAIL"),
            "no_evaluable": sum(1 for p in pasables if p["status"] == "NO_EVALUABLE"),
            "pendiente": sum(1 for p in pasables if p["status"] == "PENDIENTE"),
            "sin_cara": sum(1 for p in pases["pases"] if p["status"] == "SIN_CARA"),
        }
        agg["recall"] = (round(agg["pass"] / agg["pases_exigibles"], 4)
                         if agg["pases_exigibles"] else None)
        informe["cameras"][cam] = {
            "recall": agg,
            "segmentos": dict(cam_data.get("segmentos") or {}),
            "pases": pases,
            "cruces": cross,
        }

    tot = {"pases_exigibles": 0, "pass": 0, "fail": 0,
           "no_evaluable": 0, "pendiente": 0, "sin_cara": 0}
    for c in informe["cameras"].values():
        for k in tot:
            tot[k] += int(c["recall"].get(k) or 0)
    tot["recall"] = (round(tot["pass"] / tot["pases_exigibles"], 4)
                     if tot["pases_exigibles"] else None)
    tot["cruces_perdidos"] = sum(int(c["cruces"].get("perdidos") or 0)
                                 for c in informe["cameras"].values())
    tot["cruces_espurios"] = sum(int(c["cruces"].get("espurios") or 0)
                                 for c in informe["cameras"].values())
    informe["total"] = tot
    informe["gates"] = {
        # Un recall del 100 % solo es válido si TODO el alcance comprometido es
        # evaluable: con NO_EVALUABLE o PENDIENTE no se puede afirmar que no se
        # haya perdido ningún pase (nunca se convierte falta de evidencia en éxito).
        "recall_100": (tot["fail"] == 0 and tot["pendiente"] == 0
                       and tot["no_evaluable"] == 0
                       and tot["pases_exigibles"] > 0),
        "sin_cruces_perdidos": tot["cruces_perdidos"] == 0,
        "sin_cruces_espurios": tot["cruces_espurios"] == 0,
    }
    try:
        from .segments import write_json_atomic
        write_json_atomic(os.path.join(cfg.data_dir, "informe.json"), informe)
    except OSError:
        pass
    return informe


def _git_commit(root: str) -> str:
    import subprocess
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=10)
        return (r.stdout or "").strip()
    except (subprocess.SubprocessError, OSError):
        return ""
