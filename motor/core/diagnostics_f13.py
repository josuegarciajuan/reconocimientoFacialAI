"""Diagnóstico F13 — normalización de solo lectura del status del stream.

Funciones puras (sin modelos, sin OpenCV, sin abrir RTSP) que construyen el
contrato congelado F13API §6: ``schema_version=1``, ``null`` + ``missing_fields``
para datos ausentes (nunca 0 inventado), estados de frescura
``fresh``/``datos_atrasados``/``sin_datos``/``desconocido`` y separación
explícita de capturas vs personas únicas. Solo agregados.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time

SCHEMA_VERSION = 1
FRESH_MAX_S = 60.0


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        if not math.isfinite(fv):
            return None
        return fv
    return None


def _int_or_none(v):
    f = _num(v)
    if f is None:
        return None
    try:
        return int(f)
    except (OverflowError, ValueError):
        return None


def _dig(data, path, missing=None, key_name=None):
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            cur = None
            if missing is not None:
                missing.add(key_name or path)
            return None
    return cur


def _add_missing(missing, key, value):
    if value is None and missing is not None:
        missing.add(key)
    return value


def _summary_block(x):
    if not isinstance(x, dict):
        return None
    return {
        "n": _int_or_none(x.get("n")),
        "p50": _num(x.get("p50")),
        "p95": _num(x.get("p95")),
        "max": _num(x.get("max")),
        "avg": _num(x.get("avg")),
    }


def freshness_state(ts, now, *, fresh_max_s: float = FRESH_MAX_S):
    f = _num(ts)
    if f is None:
        return "desconocido", None, ["ts_ausente"]
    age = max(0.0, float(now) - f)
    if age <= float(fresh_max_s):
        return "fresh", age, []
    return "datos_atrasados", age, [f"age_s>{int(fresh_max_s)}"]


def read_status_file(path: str, now: float, *,
                     fresh_max_s: float = FRESH_MAX_S):
    """Lee un status JSON -> ``(status|None, block)`` con estado de frescura."""
    if not path or not os.path.isfile(path):
        return None, {
            "status": None, "ts": None, "age_s": None,
            "estado": "sin_datos", "freshness": "sin_datos",
            "umbral_s": int(fresh_max_s),
            "motivos": ["status_no_existe"],
        }
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return None, {
            "status": None, "ts": None, "age_s": None,
            "estado": "desconocido", "freshness": "desconocido",
            "umbral_s": int(fresh_max_s),
            "motivos": ["json_invalido"],
        }
    if not isinstance(data, dict) or _num(data.get("ts")) is None:
        return None, {
            "status": None, "ts": None, "age_s": None,
            "estado": "desconocido", "freshness": "desconocido",
            "umbral_s": int(fresh_max_s),
            "motivos": ["status_sin_ts_o_invalido"],
        }
    if not any(k in data for k in ("cameras", "inference", "events")):
        return None, {
            "status": None, "ts": _num(data.get("ts")), "age_s": None,
            "estado": "desconocido", "freshness": "desconocido",
            "umbral_s": int(fresh_max_s),
            "motivos": ["status_sin_campos_esperados"],
        }
    estado, age, motivos = freshness_state(data.get("ts"), now,
                                           fresh_max_s=fresh_max_s)
    return data, {
        "status": estado, "ts": _num(data.get("ts")), "age_s": age,
        "freshness": estado, "estado": estado,
        "umbral_s": int(fresh_max_s), "motivos": motivos,
    }


def _cameras_block(status, missing, configuradas=None):
    cams = status.get("cameras") if isinstance(status, dict) else None
    if isinstance(cams, dict):
        cams = list(cams.values())
    if not isinstance(cams, list):
        missing.add("cameras")
        return {"configuradas": None, "presentes": None, "ok": None,
                "degradadas": None, "error": None, "ausentes": None}
    presentes = len(cams)
    ok = deg = err = 0
    for c in cams:
        if not isinstance(c, dict):
            err += 1
            continue
        if c.get("error") or c.get("last_error") or str(
                (c.get("capture") or {}).get("state") or "").lower() in (
                    "error", "failed"):
            err += 1
            continue
        fa = _num(c.get("frame_age_s"))
        cst = str((c.get("capture") or {}).get("state") or "").lower()
        if (fa is not None and fa > 30.0) or cst not in ("", "ok", "running"):
            deg += 1
        else:
            ok += 1
    cfg = configuradas if configuradas is not None else status.get(
        "cameras_configuradas")
    if cfg is None:
        cfg = status.get("cameras_total")
    cfg_i = _int_or_none(cfg)
    if cfg_i is None:
        # Fallback explícito: las presentes en el status (se indica en notas).
        cfg_i = presentes
    return {"configuradas": cfg_i, "presentes": presentes, "ok": ok,
            "degradadas": deg, "error": err,
            "ausentes": max(0, cfg_i - presentes)}


def _attempts_block(inf, missing):
    """Bloque versionado de intentos V4/S02; ausente -> ``None`` + missing."""
    att = inf.get("attempts") if isinstance(inf, dict) else None
    if not isinstance(att, dict):
        if missing is not None:
            missing.add("attempts")
        return None
    counters = att.get("counters")
    counters_out = None
    if isinstance(counters, dict):
        counters_out = {str(k): _int_or_none(v)
                        for k, v in sorted(counters.items())}
    timings = att.get("timings_monotonic_s")
    timings_out = None
    if isinstance(timings, dict):
        timings_out = {str(k): _summary_block(v)
                       for k, v in sorted(timings.items())}
    out = {
        "version": _int_or_none(att.get("version")),
        "total": _int_or_none(att.get("total")),
        "inferences_real": _int_or_none(att.get("inferences_real")),
        "detector_ok": _int_or_none(att.get("detector_ok")),
        "post_failure": _int_or_none(att.get("post_failure")),
        "errors": _int_or_none(att.get("errors")),
        "counters": counters_out,
        "timings_monotonic_s": timings_out,
        "clock_domains": (dict(att.get("clock_domains"))
                          if isinstance(att.get("clock_domains"), dict)
                          else None),
    }
    for key in ("total", "inferences_real", "detector_ok",
                "post_failure"):
        if out[key] is None and missing is not None:
            missing.add(f"attempts.{key}")
    if counters_out is None and missing is not None:
        missing.add("attempts.counters")
    if timings_out is None and missing is not None:
        missing.add("attempts.timings_monotonic_s")
    return out


def _process_block(status, proc=None, missing=None):
    base = {
        "rf_stream_cpu_pct": None, "rf_stream_rss_mb": None,
        "psi": {"cpu": {}, "io": {}, "memory": {}},
        "loadavg": None, "cpu_count": None,
        "threads": _int_or_none((status or {}).get("threads")),
        "capture_max_fps": _num((status or {}).get("capture_max_fps")),
    }
    if isinstance(proc, dict):
        for k in ("rf_stream_cpu_pct", "rf_stream_rss_mb", "psi",
                  "loadavg", "cpu_count"):
            if k in proc:
                base[k] = proc[k]
    if missing is not None:
        for k in ("rf_stream_cpu_pct", "rf_stream_rss_mb"):
            if base.get(k) is None:
                missing.add(f"process.{k}")
    return base


def normalize_resumen(status, local_id="1", now=None, *,
                      fresh_max_s: float = FRESH_MAX_S,
                      proc: dict | None = None,
                      camaras_configuradas: int | None = None,
                      freshness_block: dict | None = None):
    """Construye la respuesta `accion=resumen` (scope live) del contrato."""
    if now is None:
        now = time.time()
    missing: set[str] = set()
    local = str(local_id or "1")
    if not isinstance(status, dict) or _num(status.get("ts")) is None:
        estado = "desconocido" if status is not None else "sin_datos"
        motivos = ["status_sin_ts_o_invalido"] if status is not None else [
            "status_no_existe"]
        base = {
            "schema_version": SCHEMA_VERSION, "local_id": local,
            "scope": "live", "generated_at": float(now),
            "status": None,
            "freshness": {"estado": estado,
                          "umbral_s": int(fresh_max_s), "motivos": motivos},
            "health": None, "cameras": None,
            "process": _process_block({}, proc, None),
            "counter_scope": "live", "counters": None,
            "funnel": None, "latency": None, "loss_reasons": None,
            "hq": None, "rescue": None, "attempts": None, "trace": None,
            "metrics_version": None,
            "missing_fields": [], "by_camera_available": False,
        }
        keys = [
            "status", "health", "cameras.configuradas", "cameras.presentes",
            "counters.events_total", "counters.faces", "counters.matches",
            "counters.provisional", "counters.deferred", "counters.discarded",
            "funnel.events", "funnel.faces", "funnel.faces_conserved",
            "funnel.identificaciones.personas_unicas",
            "latency.inference", "latency.end_to_end", "loss_reasons.sin_cara",
            "hq.enabled", "rescue.queued", "attempts.inferences_real",
            "attempts.total", "trace.eventos_con_inferencia_real",
        ]
        base["missing_fields"] = keys
        return base
    st = status
    ts = _num(st.get("ts"))
    if freshness_block:
        fres_estado = freshness_block.get("freshness") or freshness_block.get(
            "estado") or "fresh"
        age = freshness_block.get("age_s")
        motivos = list(freshness_block.get("motivos") or [])
    else:
        fres_estado, age, motivos = freshness_state(ts, now,
                                                    fresh_max_s=fresh_max_s)
    started = _num(st.get("started_at"))
    if started is None:
        el = _num(st.get("elapsed_s"))
        started = (ts - el) if (el is not None and ts is not None) else None
    status_block = {
        "ts": ts, "age_s": None if age is None else round(float(age), 3),
        "freshness": fres_estado, "mode": st.get("mode"),
        "generation": st.get("generation"),
        "elapsed_s": _num(st.get("elapsed_s")),
        "started_at": started,
    }
    h = st.get("health") if isinstance(st.get("health"), dict) else {}
    health = {
        "state": h.get("state"), "capture_state": h.get("capture_state"),
        "pipeline_state": h.get("pipeline_state"),
        "reasons": list(h.get("reasons") or []) if h else None,
        "restart_required": h.get("restart_required") if h else None,
    }
    if not h:
        missing.add("health")
    cams = _cameras_block(st, missing, camaras_configuradas)
    proc_block = _process_block(st, proc, missing)

    def dog(key, default_path=None, missing_key=None):
        val = _dig(st, key, missing, missing_key or key)
        if val is None and default_path:
            val = _dig(st, default_path)
        return val

    counters = {
        "events_total": _int_or_none(_dig(st, "events.total", missing,
                                          "counters.events_total")),
        "events_kept": _int_or_none(_dig(st, "events.kept_evidence", missing,
                                         "counters.events_kept")),
        "processed": _int_or_none(_dig(st, "inference.processed", missing,
                                      "counters.processed")),
        "faces": _int_or_none(_dig(st, "inference.faces", missing,
                                   "counters.faces")),
        "matches": _int_or_none(_dig(st, "inference.matches", missing,
                                     "counters.matches")),
        "provisional": _int_or_none(_dig(st, "inference.provisional", missing,
                                          "counters.provisional")),
        "reinforced": _int_or_none(_dig(st, "inference.reinforced", missing,
                                        "counters.reinforced")),
        "deferred": _int_or_none(_dig(st, "inference.deferred", missing,
                                      "counters.deferred")),
        "discarded": _int_or_none(_dig(st, "inference.discarded", missing,
                                       "counters.discarded")),
        "errors": _int_or_none(_dig(st, "inference.errors", missing,
                                    "counters.errors")),
        "candidate_expired": _int_or_none(_dig(
            st, "inference.identity.candidate_expired", missing,
            "counters.candidate_expired")),
        "candidates_active": _int_or_none(_dig(
            st, "inference.identity.candidates_active", missing,
            "counters.candidates_active")),
        "pending": _int_or_none(_dig(st, "inference.pending", missing,
                                     "counters.pending")),
    }
    if counters["pending"] is None:
        bp = _dig(st, "broker.pending")
        if bp is not None:
            counters["pending"] = _int_or_none(bp)
            missing.discard("counters.pending")

    def cand(key):
        return _int_or_none(_dig(st, f"candidates.{key}", missing,
                                 f"funnel.candidates.{key}"))

    faces = counters["faces"]
    disc = counters["discarded"]
    faces_conserved = (faces - disc) if (faces is not None
                                         and disc is not None) else None
    if faces_conserved is None:
        missing.add("funnel.faces_conserved")
    capturas = None
    if all(counters[k] is not None for k in ("matches", "provisional",
                                             "reinforced")):
        capturas = (counters["matches"] + counters["provisional"]
                    + counters["reinforced"])
    else:
        missing.add("funnel.identificaciones.capturas")
    pub = st.get("inference", {}).get("publication") if isinstance(
        st.get("inference"), dict) else None
    published = {
        "applied": _int_or_none((pub or {}).get("applied")) if isinstance(
            pub, dict) else None,
        "duplicates": _int_or_none((pub or {}).get("duplicates")) if isinstance(
            pub, dict) else None,
        "errors": _int_or_none((pub or {}).get("errors")) if isinstance(
            pub, dict) else None,
        "evidence": (dict((pub or {}).get("evidence") or {})
                     if isinstance(pub, dict) else None),
    }
    if not isinstance(pub, dict):
        missing.add("funnel.published")
    funnel = {
        "events": counters["events_total"],
        "events_kept": counters["events_kept"],
        "candidates": {k: cand(k) for k in (
            "accepted", "replaced", "stale", "shed", "full")},
        "processed": counters["processed"],
        "faces": faces,
        "faces_conserved": faces_conserved,
        "faces_discarded": disc,
        "faces_no_face_events": _add_missing(
            missing, "funnel.faces_no_face_events", None),
        "published": published,
        "identificaciones": {"capturas": capturas,
                             "personas_unicas": _add_missing(
                                 missing,
                                 "funnel.identificaciones.personas_unicas",
                                 None)},
    }
    inf = st.get("inference") if isinstance(st.get("inference"), dict) else {}
    attempts_block = _attempts_block(inf, missing)
    broker_st = st.get("broker") if isinstance(st.get("broker"), dict) else {}
    att_real = (attempts_block or {}).get("inferences_real")
    events_con_real = _int_or_none(broker_st.get("events_processed"))
    if events_con_real is None:
        missing.add("trace.eventos_con_inferencia_real")
    trace = {
        "eventos_abiertos": counters["events_total"],
        "eventos_con_candidato": _int_or_none(
            broker_st.get("events_created")),
        "eventos_con_inferencia_real": events_con_real,
        "eventos_sin_inferencia": _int_or_none(broker_st.get("events_lost")),
        "eventos_pendientes_recuperacion": _int_or_none(
            broker_st.get("events_pending_recovery")),
        "eventos_sin_resolver": _int_or_none(
            broker_st.get("events_unresolved")),
        "inferencias_reales": att_real,
        "liberaciones_sin_inferencia": (
            None if attempts_block is None
            or attempts_block.get("total") is None
            or attempts_block.get("inferences_real") is None
            else max(0, int(attempts_block["total"])
                     - int(attempts_block["inferences_real"]))),
        "fallo_posterior": (attempts_block or {}).get("post_failure"),
        "detecciones_caras": counters["faces"],
        "clasificacion_capturas": capturas,
        "publicacion": published,
    }
    latency = {
        "inference": _summary_block(inf.get("latency_s")),
        "queue_wait": _summary_block(inf.get("queue_wait_s")),
        "frame_age": _summary_block(inf.get("frame_age_s")),
        "end_to_end": _summary_block(inf.get("end_to_end_s")),
        "lock_wait_s": _num(inf.get("lock_wait_s")),
        "bd_e2e": None,
    }
    if latency["inference"] is None:
        missing.add("latency.inference")
    if latency["end_to_end"] is None:
        missing.add("latency.end_to_end")
    missing.add("latency.bd_e2e")

    ident = inf.get("identity") if isinstance(inf.get("identity"), dict) else {}
    discard = ident.get("discard_reasons") if isinstance(
        ident.get("discard_reasons"), dict) else None
    defer = ident.get("defer_reasons") if isinstance(
        ident.get("defer_reasons"), dict) else None

    def motivo(d, key, label):
        if d is None:
            missing.add(f"loss_reasons.{label}")
            return None
        return _int_or_none(d.get(key, 0)) or 0

    hq = st.get("hq") if isinstance(st.get("hq"), dict) else {}
    hq_enabled = hq.get("enabled") if isinstance(hq, dict) else None
    hq_paused = _dig(st, "hq.manager.stats.paused")
    hq_last_err = _dig(st, "hq.manager.last_error")
    if hq_enabled is None and not hq:
        hq_no_disp = _add_missing(missing, "loss_reasons.hq_no_disponible",
                                  None)
    else:
        hq_no_disp = bool(hq_enabled is False
                          or (isinstance(hq_paused, (int, float))
                              and hq_paused > 0)
                          or (hq_last_err not in (None, "", "none", "ok")))
    hq_budget = _dig(st, "hq.manager.stats.budget_dropped")
    hq_late = (None if hq_budget is None else
               bool(_num(hq_budget) and _num(hq_budget) > 0))
    if hq_late is None:
        missing.add("loss_reasons.hq_fuera_de_tiempo")
    sat = st.get("broker", {}).get("saturated") if isinstance(
        st.get("broker"), dict) else None
    if sat is None:
        missing.add("loss_reasons.saturacion")
    pend_vals = [
        _int_or_none(_dig(st, "inference.rescue.queued")),
        _int_or_none(_dig(st, "inference.hq_queued")),
        _int_or_none(_dig(st, "inference.identity.pending_publications")),
        _int_or_none(_dig(st, "broker.pending")),
        _int_or_none(_dig(st, "inference.pending")),
        _int_or_none(_dig(st, "consolidation.pending")),
    ]
    pend_known = [v for v in pend_vals if v is not None]
    pendiente_rec = sum(pend_known) if pend_known else _add_missing(
        missing, "loss_reasons.pendiente_recuperacion", None)
    loss_reasons = {
        "sin_cara": _add_missing(missing, "loss_reasons.sin_cara", None),
        "small_face": motivo(discard, "small_face", "small_face"),
        "low_sharpness": motivo(discard, "low_sharpness", "low_sharpness"),
        "low_det_score": motivo(discard, "low_det_score", "low_det_score"),
        "low_faceness": motivo(discard, "low_faceness", "low_faceness"),
        "candidate_pending": motivo(defer, "candidate_pending",
                                    "candidate_pending"),
        "small_face_existing": motivo(defer, "small_face_existing",
                                      "small_face_existing"),
        "accumulating": motivo(defer, "accumulating", "accumulating"),
        "gray_pending": motivo(defer, "gray_pending", "gray_pending"),
        "hq_no_disponible": hq_no_disp,
        "hq_fuera_de_tiempo": hq_late,
        "saturacion": sat,
        "pendiente_recuperacion": pendiente_rec,
        "identidad_no_resuelta": _add_missing(
            missing, "loss_reasons.identidad_no_resuelta",
            counters["deferred"]),
        "fuentes": {
            "small_face": "st.inference.identity.discard_reasons",
            "low_sharpness": "st.inference.identity.discard_reasons",
            "low_det_score": "st.inference.identity.discard_reasons",
            "low_faceness": "st.inference.identity.discard_reasons",
            "candidate_pending": "st.inference.identity.defer_reasons",
            "small_face_existing": "st.inference.identity.defer_reasons",
            "accumulating": "st.inference.identity.defer_reasons",
            "gray_pending": "st.inference.identity.defer_reasons",
            "sin_cara": None,
            "hq_no_disponible": "st.hq",
            "hq_fuera_de_tiempo": None,
            "saturacion": "st.broker.saturated",
            "pendiente_recuperacion": "st.broker/inference/consolidation",
            "identidad_no_resuelta": "st.inference.deferred",
        },
    }
    hq_block = {
        "enabled": hq_enabled,
        "manager": hq.get("manager") if isinstance(hq, dict) else None,
        "candidates": hq.get("candidates") if isinstance(hq, dict) else None,
        "hq_queued": _add_missing(missing, "hq.hq_queued", _int_or_none(
            _dig(st, "inference.hq_queued"))),
        "hq_faces": _add_missing(missing, "hq.hq_faces", _int_or_none(
            _dig(st, "inference.hq_faces"))),
    }
    resc = st.get("inference", {}).get("rescue") if isinstance(
        inf, dict) else None
    rescue_block = {}
    for k in ("queued", "done", "matched", "rejected", "breaker_trips"):
        val = _int_or_none(_dig(inf, f"rescue.{k}")) if isinstance(
            resc, dict) else None
        if resc is not None and k == "rejected" and val is None:
            val = _int_or_none(_dig(inf, "rescue.rejected_total"))
        rescue_block[k] = _add_missing(missing, f"rescue.{k}", val)
    out = {
        "schema_version": SCHEMA_VERSION, "local_id": local,
        "scope": "live", "generated_at": float(now),
        "status": status_block,
        "freshness": {"estado": fres_estado,
                      "umbral_s": int(fresh_max_s), "motivos": motivos},
        "health": health, "cameras": cams, "process": proc_block,
        "counter_scope": "live", "counters": counters, "funnel": funnel,
        "latency": latency, "loss_reasons": loss_reasons,
        "hq": hq_block, "rescue": rescue_block,
        "attempts": attempts_block, "trace": trace,
        "metrics_version": _int_or_none(inf.get("metrics_version")),
        "missing_fields": sorted(missing),
        "by_camera_available": False,
    }
    return out


def _cam_estado(c):
    if not isinstance(c, dict):
        return "error"
    if c.get("error") or c.get("last_error") or str(
            (c.get("capture") or {}).get("state") or "").lower() in (
                "error", "failed"):
        return "error"
    fa = _num(c.get("frame_age_s"))
    cst = str((c.get("capture") or {}).get("state") or "").lower()
    if (fa is not None and fa > 30.0) or cst not in ("", "ok", "running"):
        return "degradada"
    return "ok"


def normalize_camaras(status, local_id="1", now=None, *, filters=None,
                      fresh_max_s: float = FRESH_MAX_S):
    """Respuesta `accion=camaras` (scope live) con filtros y paginación."""
    if now is None:
        now = time.time()
    filters = dict(filters or {})
    missing: set[str] = set()
    if not isinstance(status, dict) or not isinstance(
            status.get("cameras"), (list, dict)):
        return {
            "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
            "scope": "live", "generated_at": float(now),
            "freshness": {"estado": "sin_datos" if status is None
                          else "desconocido"},
            "cameras": [], "total": 0, "page": 1, "per_page": 50,
            "missing_fields": ["status.cameras"],
            "by_camera_available": False,
        }
    cams = status.get("cameras")
    if isinstance(cams, dict):
        cams = [{"camera_id": k, **v} if isinstance(v, dict) else v
                for k, v in cams.items()]
    cam_filter = str(filters.get("camara") or filters.get("camera_id") or "")
    estado_filter = str(filters.get("estado") or "")
    rows = []
    for c in cams:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("camera_id") or c.get("id") or c.get("cam") or "")
        est = _cam_estado(c)
        if cam_filter and cid != cam_filter:
            continue
        if estado_filter and est != estado_filter:
            continue
        cap = c.get("capture") if isinstance(c.get("capture"), dict) else {}
        rows.append({
            "camera_id": cid, "estado": est,
            "error": bool(c.get("error")) if "error" in c else None,
            "last_error": c.get("last_error"),
            "fps": _num(c.get("fps")),
            "processed_fps_15s": _num(c.get("processed_fps_15s")),
            "processed_fps_60s": _num(c.get("processed_fps_60s")),
            "decoded_fps_60s": _num(cap.get("decoded_fps_60s")),
            "delivered_fps_60s": _num(cap.get("delivered_fps_60s")),
            "source_fps": _num(cap.get("source_fps")),
            "capture_state": cap.get("state"),
            "child_alive": cap.get("child_alive"),
            "resolution": {
                "width": _int_or_none(cap.get("width")),
                "height": _int_or_none(cap.get("height")),
                "codec": cap.get("codec"),
                "profile": cap.get("profile"),
                "transport": cap.get("transport"),
            },
            "stream_profile": c.get("stream_profile"),
            "time_to_first_frame_s": _num(cap.get("time_to_first_frame_s")),
            "open_attempts": _int_or_none(cap.get("open_attempts")),
            "open_failures": _int_or_none(cap.get("open_failures")),
            "frame_age_s": _num(c.get("frame_age_s")),
            "last_frame_ts": _num(c.get("last_frame_ts")),
            "events": _int_or_none(c.get("events")),
            "crossings": _int_or_none(c.get("crossings")),
            "reconnects": _int_or_none(c.get("reconnects")),
            "decode_errors": _int_or_none(cap.get("decode_errors")),
            "read_failures": _int_or_none(cap.get("read_failures")),
            "frames_read": _int_or_none(cap.get("frames_read")),
            "dropped": _int_or_none(cap.get("dropped")),
            "buffers": c.get("buffer"),
            # Aún no hay por cámara en status (F13API §3): null, no 0.
            "calidad": None, "hq": None, "latencia": None,
        })
    total = len(rows)
    page = max(1, _int_or_none(filters.get("page")) or 1)
    per_page = _int_or_none(filters.get("per_page")) or 50
    per_page = max(1, min(200, per_page))
    start = (page - 1) * per_page
    missing.update({"calidad_por_camara", "hq_por_camara",
                    "latencia_por_camara"})
    out = {
        "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
        "scope": "live", "generated_at": float(now),
        "freshness": {"estado": freshness_state(status.get("ts"), now,
                                                fresh_max_s=fresh_max_s)[0]},
        "cameras": rows[start:start + per_page], "total": total,
        "page": page, "per_page": per_page,
        "filters": {"camara": cam_filter or None,
                    "estado": estado_filter or None},
        "missing_fields": sorted(missing),
        "by_camera_available": False,
    }
    if filters.get("desde") or filters.get("hasta"):
        out["nota"] = "filtro_fecha_ignorado_en_live"
    return out


def normalize_motivos(status, local_id="1", now=None, *, filters=None,
                      fresh_max_s: float = FRESH_MAX_S):
    """Respuesta `accion=motivos` (scope live) separada por rama."""
    if now is None:
        now = time.time()
    filters = dict(filters or {})
    resumen = normalize_resumen(status, local_id, now,
                                fresh_max_s=fresh_max_s)
    lr = resumen.get("loss_reasons") or {}
    counters = resumen.get("counters") or {}
    cam_filter = str(filters.get("camara") or "")
    by_cam = False
    source_lr = lr
    if cam_filter and isinstance(status, dict):
        per = _dig(status, "inference.by_camera")
        if isinstance(per, dict) and isinstance(per.get(cam_filter), dict):
            by_cam = True
            # Estructura opcional por cámara si el motor la añade en el futuro.
            pc = per[cam_filter]
            source_lr = dict(lr)
            for k in ("small_face", "low_sharpness", "low_det_score",
                      "low_faceness", "candidate_pending",
                      "small_face_existing", "accumulating", "gray_pending"):
                if isinstance(pc.get("discard_reasons"), dict) and k in (
                        "small_face", "low_sharpness", "low_det_score",
                        "low_faceness"):
                    source_lr[k] = _int_or_none(
                        pc["discard_reasons"].get(k, 0)) or 0
                elif isinstance(pc.get("defer_reasons"), dict) and k in (
                        "candidate_pending", "small_face_existing",
                        "accumulating", "gray_pending"):
                    source_lr[k] = _int_or_none(
                        pc["defer_reasons"].get(k, 0)) or 0
    total = counters.get("faces") if counters.get("faces") else None
    ramas = {
        "sin_cara": "sin_cara",
        "small_face": "discard", "low_sharpness": "discard",
        "low_det_score": "discard", "low_faceness": "discard",
        "candidate_pending": "defer", "small_face_existing": "defer",
        "accumulating": "defer", "gray_pending": "defer",
        "hq_no_disponible": "global", "hq_fuera_de_tiempo": "global",
        "saturacion": "global", "pendiente_recuperacion": "global",
        "identidad_no_resuelta": "global",
    }
    rows = []
    for motivo, rama in ramas.items():
        val = source_lr.get(motivo)
        n = val if isinstance(val, (int, float)) and not isinstance(
            val, bool) else None
        if cam_filter and isinstance(val, bool):
            n = None if not by_cam else val
        if cam_filter and val is not None and not isinstance(val, bool) \
                and not by_cam:
            # Sin desglose por cámara: no inventar; solo global declarado.
            n = None
        pct = None
        if n is not None and total:
            pct = round(100.0 * float(n) / float(total), 2)
        rows.append({
            "motivo": motivo, "rama": rama, "n": n,
            "pct": pct, "valor": val if isinstance(val, bool) else n,
            "fuente": (lr.get("fuentes") or {}).get(motivo),
        })
    missing = list(resumen.get("missing_fields") or [])
    if cam_filter and not by_cam:
        missing.append("by_camera")
    return {
        "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
        "scope": "live", "generated_at": float(now),
        "freshness": resumen.get("freshness"),
        "camara": cam_filter or None,
        "by_camera_available": by_cam,
        "motivos": rows,
        "por_rama": {
            "sin_cara": [r["motivo"] for r in rows
                         if r["rama"] == "sin_cara"],
            "discard": [r["motivo"] for r in rows if r["rama"] == "discard"],
            "defer": [r["motivo"] for r in rows if r["rama"] == "defer"],
            "global": [r["motivo"] for r in rows if r["rama"] == "global"],
        },
        "missing_fields": sorted(set(missing)),
    }


def foto_ficha(sidecar, latency=None, foto_bd=None, avist=None, *,
               local_id="1"):
    """Ficha por fotografía: persistido + ``null``/``faltantes`` (F13API §5)."""
    sc = sidecar if isinstance(sidecar, dict) else {}
    fb = foto_bd if isinstance(foto_bd, dict) else {}
    av = avist if isinstance(avist, dict) else {}
    lat = latency if isinstance(latency, dict) else {}
    faltantes: set[str] = set()
    foto_id = sc.get("foto_id") or av.get("foto_id") or fb.get("id")
    if foto_id is None:
        faltantes.add("foto_id")

    def val(d, keys):
        for k in keys:
            if isinstance(d, dict) and k in d and d[k] is not None:
                return d[k]
        return None

    n_frames = val(sc, ["n_frames"])
    if n_frames is None:
        faltantes.add("fotogramas_considerados")
    for key in ("resolucion_facial_final", "resolucion_imagen_original",
                "resolucion_imagen_final", "tratamientos.sr",
                "tratamientos.display_upscaled", "tratamientos.adaptativo",
                "fotogramas_mfsr", "tiempo_procesamiento_s"):
        pass
    res_final = sc.get("resolucion_facial_final")
    res_orig_w = _int_or_none(val(fb, ["original_width"]))
    res_orig_h = _int_or_none(val(fb, ["original_height"]))
    proc_w = _int_or_none(val(fb, ["processed_width"]))
    proc_h = _int_or_none(val(fb, ["processed_height"]))
    if res_final is None:
        faltantes.add("resolucion_facial_final")
    if res_orig_w is None or res_orig_h is None:
        faltantes.add("resolucion_imagen_original")
    if proc_w is None or proc_h is None:
        faltantes.add("resolucion_imagen_final")
    hq = val(fb, ["generada_hq"])
    sr = val(fb, ["sr_applied"])
    up = val(fb, ["display_upscaled"])
    enh = sc.get("enhancement")
    if hq is None:
        faltantes.add("tratamientos.generada_hq")
    if sr is None:
        faltantes.add("tratamientos.sr")
    if up is None:
        faltantes.add("tratamientos.display_upscaled")
    if enh is None:
        faltantes.add("tratamientos.adaptativo")
    if sc.get("n_frames_mfsr") is None:
        faltantes.add("fotogramas_mfsr")
    e2e = None
    if isinstance(lat, dict):
        e2e = _num(lat.get("e2e_s"))
    if e2e is None:
        faltantes.add("tiempo_procesamiento_s")
    if "source" not in sc:
        faltantes.add("origen_stream")
    qlabel = val(fb, ["quality_label"])
    if qlabel is None:
        faltantes.add("calidad.quality_label")
    person = val(sc, ["person"]) or val(av, ["person"])
    verdict = val(sc, ["verdict"])
    reason = val(sc, ["reason"])
    # Subconjunto seguro: sin embedding, bboxes, URLs ni credenciales.
    sidecar_seguro = {
        k: sc.get(k) for k in (
            "clave", "generation", "session_key", "track_key", "event_id",
            "local_id", "camera_id", "ts", "capture_ts", "estado", "verdict",
            "reason", "evidence_state", "evidence_role", "source",
            "n_frames", "n_caras", "mejor_lado_px", "mejor_nitidez",
            "mejor_faceness", "pose_mejor", "calidad", "p_fiable",
            "foto_id", "rep_key")
        if k in sc
    }
    sidecar_seguro["person_cod"] = person
    out = {
        "schema_version": SCHEMA_VERSION, "local_id": str(local_id),
        "foto_id": foto_id,
        "sidecar": sidecar_seguro,
        "foto_bd": {
            "id": _int_or_none(fb.get("id")),
            "captured_at": fb.get("captured_at"),
            "original_width": res_orig_w, "original_height": res_orig_h,
            "processed_width": proc_w, "processed_height": proc_h,
            "original_face_width": _int_or_none(
                fb.get("original_face_width")),
            "original_face_height": _int_or_none(
                fb.get("original_face_height")),
            "original_sharpness": _num(fb.get("original_sharpness")),
            "quality_label": qlabel,
        },
        "avistamiento": {
            "id": _int_or_none(av.get("id")),
            "estado": av.get("estado"),
            "metodo": av.get("metodo"),
            "mejor_lado_px": _num(av.get("mejor_lado_px")),
            "mejor_nitidez": _num(av.get("mejor_nitidez")),
            "mejor_faceness": _num(av.get("mejor_faceness")),
        },
        "resolucion_facial_original": _num(sc.get("mejor_lado_px")),
        "resolucion_facial_final": _num(res_final),
        "calidad": {
            "sharpness": _num(sc.get("mejor_nitidez")),
            "faceness": _num(sc.get("mejor_faceness")),
            "calidad": _num(sc.get("calidad")),
            "p_fiable": _num(sc.get("p_fiable")),
            "quality_label": qlabel,
        },
        "origen_stream": sc.get("source") if "source" in sc else None,
        "tratamientos": {
            "generada_hq": _int_or_none(hq), "sr_applied": _int_or_none(sr),
            "display_upscaled": _int_or_none(up),
            "adaptativo": dict(enh) if isinstance(enh, dict) else None,
        },
        "fotogramas_considerados": _int_or_none(n_frames),
        "fotogramas_mfsr": _int_or_none(sc.get("n_frames_mfsr")),
        "metodo_recuperacion": {
            "verdict": verdict, "reason": reason,
            "origen": sc.get("source") if "source" in sc else None,
        },
        "motivo_no_identificacion": (reason if not person else None),
        "tiempo_procesamiento_s": e2e,
        "latencia": {"e2e_s": e2e, "cam": lat.get("cam"),
                     "frame_ts": _num(lat.get("frame_ts"))},
        "persona_identificada": bool(person),
        "faltantes": sorted(faltantes),
        "missing_fields": sorted(faltantes),
        "privacidad": "solo_agregados",
    }
    return out


def build_serie(eventos, metrica, desde, hasta, *, bucket="hour",
                camara=None):
    """Serie temporal histórica por bucket (hour|day) a partir de agregados."""
    metricas = ("eventos", "caras", "publicadas", "identificadas",
                "latencia_bd")
    if metrica not in metricas:
        return {"schema_version": SCHEMA_VERSION, "metrica": metrica,
                "error": "metrica_no_permitida", "buckets": []}
    if bucket not in ("hour", "day"):
        bucket = "hour"
    acc: dict[str, dict] = {}
    for ev in eventos or ():
        if not isinstance(ev, dict):
            continue
        ts = _num(ev.get("ts"))
        if ts is None:
            continue
        if desde is not None and ts < float(desde):
            continue
        if hasta is not None and ts > float(hasta):
            continue
        if (camara and str(ev.get("cam") or ev.get("camera_id") or "")
                != str(camara)):
            continue
        kind = ev.get("tipo") or ev.get("metrica") or metrica
        if metrica == "eventos" and ev.get("metrica") not in (
                None, "eventos"):
            if kind != "evento":
                continue
        fmt = "%Y-%m-%d %H:00" if bucket == "hour" else "%Y-%m-%d"
        key = time.strftime(fmt, time.gmtime(ts))
        b = acc.setdefault(key, {"ts": key, "valor": 0.0, "n": 0})
        if metrica == "latencia_bd":
            v = _num(ev.get("e2e_s"))
            if v is not None:
                b["valor"] += v
                b["n"] += 1
        else:
            v = _num(ev.get("valor"))
            if v is None:
                v = 1.0
            b["valor"] += v
            b["n"] += 1
    buckets = []
    for key in sorted(acc):
        b = acc[key]
        val = b["valor"]
        if metrica == "latencia_bd":
            val = (b["valor"] / b["n"]) if b["n"] else None
        buckets.append({"ts": b["ts"],
                        "valor": None if val is None else round(val, 3),
                        "n": b["n"]})
    return {"schema_version": SCHEMA_VERSION, "metrica": metrica,
            "bucket": bucket, "camara": camara or None,
            "buckets": buckets}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Diagnóstico F13 (solo lectura)")
    ap.add_argument("--status", required=True)
    ap.add_argument("--local", default="1")
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--accion", default="resumen",
                    choices=("resumen", "camaras", "motivos"))
    args = ap.parse_args(argv)
    now = args.now if args.now is not None else time.time()
    st, block = read_status_file(args.status, now)
    if args.accion == "resumen":
        out = normalize_resumen(st, args.local, now,
                                freshness_block=block)
        if st is None:
            out["freshness"]["estado"] = block["freshness"]
            out["freshness"]["motivos"] = block["motivos"]
    elif args.accion == "camaras":
        out = normalize_camaras(st, args.local, now)
    else:
        out = normalize_motivos(st, args.local, now)
    sys.stdout.write(json.dumps(out, sort_keys=True, ensure_ascii=False) +
                     "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
