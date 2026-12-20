"""Evaluador de intervalos de LAB01.4 (validación ciega).

Contrato de evaluación:
* Emparejamiento **1:1 por lado** (tipos ``left``, ``right``, ``both``) maximizando IoU
  de intervalos, con **desempate determinista** por inicio más temprano.
* Acierto = par emparejado con IoU >= umbral (0,50 por perfil).
* Denominador cero => ``"no calculable"`` (nunca 0, nunca se oculta).
* Las abstenciones se informan (``unevaluated_proportion``).
* No importa ni modifica el paquete ``josvision`` salvo tipos públicos.
"""
from __future__ import annotations

import json
import math
from typing import Iterable, Mapping, Optional

from josvision import summarize_gestures

NO_CALCULABLE = "no calculable"
TYPES = ("left", "right", "both")


def load_profile(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def interval_iou(a: Mapping, b: Mapping) -> float:
    """IoU de intervalos semiabiertos en ms."""
    a0, a1 = float(a["start_ms"]), float(a["end_ms"])
    b0, b1 = float(b["start_ms"]), float(b["end_ms"])
    if a1 <= a0 or b1 <= b0:
        return 0.0
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    union = (a1 - a0) + (b1 - b0) - inter
    return inter / union if union > 0 else 0.0


def _norm_interval(raw: Mapping, idx: int) -> dict:
    if not isinstance(raw, Mapping):
        raise ValueError(f"intervalo {idx}: se esperaba objeto")
    side = raw.get("side") or raw.get("type")
    if side not in TYPES:
        raise ValueError(f"intervalo {idx}: lado inválido {side!r}")
    start, end = raw.get("start_ms"), raw.get("end_ms")
    if start is None or end is None:
        raise ValueError(f"intervalo {idx}: faltan start_ms/end_ms")
    start, end = float(start), float(end)
    if end <= start:
        raise ValueError(f"intervalo {idx}: end_ms debe ser > start_ms")
    return {"side": side, "start_ms": round(start, 3), "end_ms": round(end, 3),
            "id": str(raw.get("id", f"{side}-{idx}"))}


def normalize_intervals(items: Iterable[Mapping]) -> list:
    out = [_norm_interval(x, i) for i, x in enumerate(items)]
    return sorted(out, key=lambda d: (d["start_ms"], d["end_ms"], d["side"], d["id"]))


def detected_intervals(events) -> list:
    """Convierte eventos ``arm.raised``/``arms.raised_both`` en intervalos por lado.

    Usa ``summarize_gestures`` (los episodios por brazo absorbidos por un bilateral no
    cuentan dos veces). Un episodio sin fin observado usa ``last_observed_us`` como cota
    y queda marcado ``incomplete=True``.
    """
    events = list(events)
    combined = summarize_gestures(events)
    last_obs = {}
    for e in events:
        if getattr(e, "event_id", None) is None:
            continue
        if getattr(e, "last_observed_us", None) is not None:
            last_obs[e.event_id] = max(last_obs.get(e.event_id, 0), e.last_observed_us)
    out = []
    for d in combined:
        side = d.get("side")
        if side not in TYPES:
            continue
        start_us = d.get("start_us")
        if start_us is None:
            continue
        end_us = d.get("end_us")
        incomplete = end_us is None
        if end_us is None:
            end_us = last_obs.get(d.get("event_id"))
        if end_us is None:
            end_us = start_us
        out.append({
            "side": side, "start_ms": round(start_us / 1000.0, 3),
            "end_ms": round(end_us / 1000.0, 3), "id": str(d.get("event_id")),
            "incomplete": incomplete,
        })
    return sorted(out, key=lambda d: (d["start_ms"], d["end_ms"], d["side"], d["id"]))


def _hungarian_max(weights: list) -> list:
    """Asignación 1:1 de máximo peso (filas <= columnas). Determinista."""
    if not weights:
        return []
    n, m = len(weights), len(weights[0])
    if n > m:
        transposed = [[weights[i][j] for i in range(n)] for j in range(m)]
        inv = _hungarian_max(transposed)
        ans = [-1] * n
        for col, row in enumerate(inv):
            if row >= 0:
                ans[row] = col
        return ans
    INF = 10 ** 30
    cost = [[-int(weights[i][j]) for j in range(m)] for i in range(n)]
    u = [0] * (n + 1)
    v = [0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(0, m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    ans = [-1] * n
    for j in range(1, m + 1):
        if p[j] != 0:
            ans[p[j] - 1] = j - 1
    return ans


def match_intervals(refs: list, dets: list, *, iou_threshold: float = 0.5) -> dict:
    """Empareja 1:1 refs/dets de un mismo tipo maximizando IoU.

    Devuelve ``{matches:[{ref,det,iou}], false_positives:[det], missed:[ref]}``.
    """
    refs = normalize_intervals(refs) if refs and "id" not in refs[0] else list(refs)
    dets = normalize_intervals(dets) if dets and "id" not in dets[0] else list(dets)
    if not refs or not dets:
        return {"matches": [], "false_positives": list(dets), "missed": list(refs)}
    n, m = len(refs), len(dets)
    big = 10 ** 6
    weights = [[0] * m for _ in range(n)]
    ious = [[0.0] * m for _ in range(n)]
    for i, r in enumerate(refs):
        for j, d in enumerate(dets):
            iou = interval_iou(r, d)
            ious[i][j] = iou
            # Primario: IoU redondeado a 1e-6. Secundario: inicio más temprano.
            tie = (n - i) * (m + 1) + (m - j)
            weights[i][j] = int(round(iou * 1_000_000)) * big + tie
    assignment = _hungarian_max(weights)
    matches, used_r, used_d = [], set(), set()
    for i, j in enumerate(assignment):
        if j < 0:
            continue
        iou = ious[i][j]
        if iou >= iou_threshold:
            matches.append({"ref": refs[i], "det": dets[j], "iou": round(iou, 6)})
            used_r.add(i)
            used_d.add(j)
    matches.sort(key=lambda x: (x["ref"]["start_ms"], x["det"]["start_ms"], x["ref"]["id"]))
    missed = [r for i, r in enumerate(refs) if i not in used_r]
    fp = [d for j, d in enumerate(dets) if j not in used_d]
    return {"matches": matches, "false_positives": fp, "missed": missed}


def _ratio(num, den):
    return NO_CALCULABLE if den == 0 else round(num / den, 6)


def _boundary_error(matches: list):
    if not matches:
        return {k: NO_CALCULABLE for k in ("start_abs_mean_ms", "end_abs_mean_ms", "abs_max_ms")}
    se = [abs(m["det"]["start_ms"] - m["ref"]["start_ms"]) for m in matches]
    ee = [abs(m["det"]["end_ms"] - m["ref"]["end_ms"]) for m in matches]
    allv = se + ee
    return {"start_abs_mean_ms": round(sum(se) / len(se), 3),
            "end_abs_mean_ms": round(sum(ee) / len(ee), 3),
            "abs_max_ms": round(max(allv), 3)}


def evaluate_intervals(refs: Iterable[Mapping], dets: Iterable[Mapping], *,
                       iou_threshold: float = 0.5, types=TYPES) -> dict:
    """Métricas por tipo y totales. Denominador cero => ``"no calculable"``."""
    refs_n = normalize_intervals(refs)
    dets_n = normalize_intervals(dets)
    per_type = {}
    tot_h = tot_fp = tot_miss = 0
    for t in types:
        rt = [x for x in refs_n if x["side"] == t]
        dt = [x for x in dets_n if x["side"] == t]
        res = match_intervals(rt, dt, iou_threshold=iou_threshold)
        hits = len(res["matches"])
        fp, miss = len(res["false_positives"]), len(res["missed"])
        tot_h += hits
        tot_fp += fp
        tot_miss += miss
        per_type[t] = {
            "references": len(rt), "detections": len(dt), "hits": hits,
            "false_positives": fp, "omissions": miss,
            "precision": _ratio(hits, len(dt)),
            "sensitivity": _ratio(hits, len(rt)),
            "boundary_error": _boundary_error(res["matches"]),
            "matches": [{"ref_id": m["ref"]["id"], "det_id": m["det"]["id"],
                         "iou": m["iou"]} for m in res["matches"]],
            "false_positive_details": [{"id": d["id"], "start_ms": d["start_ms"], "end_ms": d["end_ms"]}
                                       for d in res["false_positives"]],
            "omission_details": [{"id": r["id"], "start_ms": r["start_ms"], "end_ms": r["end_ms"]}
                                 for r in res["missed"]],
        }
    totals = {
        "references": len(refs_n), "detections": len(dets_n),
        "hits": tot_h, "false_positives": tot_fp, "omissions": tot_miss,
        "precision": _ratio(tot_h, len(dets_n)),
        "sensitivity": _ratio(tot_h, len(refs_n)),
    }
    return {"schema": "josvision.eval/1", "iou_threshold": iou_threshold,
            "per_type": per_type, "totals": totals}


def _overlaps_window(iv: Mapping, window) -> bool:
    if window is None:
        return False
    w0, w1 = float(window[0]), float(window[1])
    return iv["start_ms"] < w1 and iv["end_ms"] > w0


def _starts_in_window(iv: Mapping, window) -> bool:
    if window is None:
        return False
    w0, w1 = float(window[0]), float(window[1])
    return w0 <= iv["start_ms"] < w1


def _intersects_gap(iv: Mapping, gaps) -> bool:
    for g in gaps:
        g0, g1 = float(g[0]), float(g[1])
        if iv["start_ms"] < g1 and iv["end_ms"] > g0:
            return True
    return False


def _load_reference(reference) -> tuple:
    if isinstance(reference, Mapping):
        raw = reference.get("intervalos", reference.get("intervals", []))
        meta = dict(reference)
    else:
        raw, meta = list(reference), {}
    return normalize_intervals(raw), meta


def evaluate_take(reference, detected, *, profile: Optional[Mapping] = None,
                  iou_threshold: Optional[float] = None,
                  control_window_ms=None, sustained_window_ms=None,
                  total_ms: Optional[float] = None, evaluable_ms: Optional[float] = None,
                  gaps_ms=None, take_id: Optional[str] = None) -> dict:
    """Evalúa una toma completa contra su referencia y aplica el criterio piloto.

    ``reference``: lista de intervalos o dict ``{"intervalos": [...], ...}`` con metadatos
    opcionales (``duration_ms``, ``control_window_ms``, ``sustained_window_ms``).
    ``detected``: lista de intervalos o eventos JosVision.
    """
    prof = dict(profile or {})
    ev = prof.get("evaluation", {})
    iou_thr = float(iou_threshold if iou_threshold is not None else ev.get("iou_threshold", 0.5))
    pilot = dict(ev.get("pilot", {}))
    types = tuple(pilot.get("types", TYPES))

    refs, meta = _load_reference(reference)
    detected_list = list(detected)
    if detected_list and hasattr(detected_list[0], "event_id"):
        dets = detected_intervals(detected_list)
    else:
        dets = normalize_intervals(detected_list)

    control_window_ms = control_window_ms if control_window_ms is not None else meta.get("control_window_ms")
    sustained_window_ms = sustained_window_ms if sustained_window_ms is not None else meta.get("sustained_window_ms")
    if total_ms is None:
        total_ms = meta.get("duration_ms")
    if gaps_ms is None:
        gaps_ms = meta.get("gaps_ms")

    base = evaluate_intervals(refs, dets, iou_threshold=iou_thr, types=types)
    min_hits = float(pilot.get("min_hits_per_type", 9))
    expected = float(pilot.get("expected_per_type", 10))
    ratio = (min_hits / expected) if expected > 0 else 0.0

    def _criteria_for_type(t):
        m = base["per_type"].get(t, {})
        nref = m.get("references", 0)
        if nref == 0:
            return {"result": NO_CALCULABLE, "reason": "sin referencias de este tipo"}
        required = math.ceil(ratio * nref - 1e-9)
        hits = m.get("hits", 0)
        ok = hits >= required
        return {"result": "PASS" if ok else "FAIL", "required_hits": required,
                "hits": hits, "references": nref}

    # Duplicados en la postura sostenida: por lado, sobra todo episodio tras el primero.
    if sustained_window_ms is None:
        dup = NO_CALCULABLE
        dup_details = []
    else:
        dup = 0
        dup_details = []
        for t in types:
            in_win = [d for d in dets if d["side"] == t and _starts_in_window(d, sustained_window_ms)]
            if len(in_win) > 1:
                dup += len(in_win) - 1
                dup_details.append({"side": t, "count": len(in_win)})

    # Episodios en el minuto de control (cualquier solapamiento con la ventana).
    if control_window_ms is None:
        control = NO_CALCULABLE
        control_details = []
    else:
        cw = [d for d in dets if _overlaps_window(d, control_window_ms)]
        control = len(cw)
        control_details = [{"id": d["id"], "side": d["side"], "start_ms": d["start_ms"]} for d in cw]

    # Penalizaciones por datos ausentes: referencias que caen en un hueco declarado.
    if gaps_ms is None:
        penalties = NO_CALCULABLE
        penalty_details = []
    else:
        bad = [r for r in refs if _intersects_gap(r, gaps_ms)]
        penalties = len(bad)
        penalty_details = [{"id": r["id"], "side": r["side"], "start_ms": r["start_ms"]} for r in bad]

    # Proporción sin evaluar.
    if total_ms is None or evaluable_ms is None:
        unevaluated = NO_CALCULABLE
    elif float(total_ms) <= 0:
        unevaluated = NO_CALCULABLE
    else:
        unevaluated = round(max(0.0, (float(total_ms) - float(evaluable_ms)) / float(total_ms)), 6)

    criteria = {
        **{f"type_{t}": _criteria_for_type(t) for t in types},
        "duplicates_sustained": {
            "result": NO_CALCULABLE if dup == NO_CALCULABLE else ("PASS" if dup <= int(pilot.get("max_duplicates_sustained", 0)) else "FAIL"),
            "value": dup, "details": dup_details},
        "control_episodes": {
            "result": NO_CALCULABLE if control == NO_CALCULABLE else ("PASS" if control <= int(pilot.get("max_episodes_control_minute", 0)) else "FAIL"),
            "value": control, "details": control_details},
        "missing_data_penalties": {
            "result": NO_CALCULABLE if penalties == NO_CALCULABLE else ("PASS" if penalties <= int(pilot.get("max_missing_data_penalties", 0)) else "FAIL"),
            "value": penalties, "details": penalty_details},
    }
    results = [v["result"] for v in criteria.values()]
    if "FAIL" in results:
        overall = "FAIL"
    elif all(r == NO_CALCULABLE for r in results):
        overall = NO_CALCULABLE
    elif any(r == NO_CALCULABLE for r in results):
        overall = "PARTIAL"
    else:
        overall = "PASS"
    # Un sistema que siempre se abstiene no aprueba: sin ningún acierto con referencias, FAIL.
    if base["totals"]["references"] > 0 and base["totals"]["hits"] == 0:
        overall = "FAIL"

    return {
        **base,
        "take": take_id,
        "profile_version": prof.get("version"),
        "criteria_pilot": criteria,
        "overall": overall,
        "unevaluated_proportion": unevaluated,
        "notes": [
            "Vídeo anotado: no extrapolable a otras cámaras ni a producción.",
            "Un denominador cero se informa como 'no calculable'.",
        ],
    }
