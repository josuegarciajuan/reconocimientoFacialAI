#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Informe de captura por cámara y perfiles propuestos (V3/F12).

CLI de **solo lectura** por defecto: lee agregados de status/ledger/BD o un JSON
de fixture (``--input``) y genera el informe por cámara (JSON y Markdown) con
los perfiles propuestos. Sin ``--apply`` no escribe perfiles ni toca la BD; la
aplicación efectiva a ``camaras.calib`` se hace por el mecanismo existente del
panel/``ws.php`` (no desde este módulo).

Uso:
    python3 -m motor.audit.camera_capture_report --input agregados.json --json
    python3 -m motor.audit.camera_capture_report --input agregados.json --md
    python3 -m motor.audit.camera_capture_report --input agregados.json \
        --apply --dry-run --ruta .
    python3 -m motor.audit.camera_capture_report --revert 1:14 --ruta .

Privacidad (I7): el informe solo contiene agregados por cámara (sin imágenes,
embeddings, personas, URLs ni credenciales).
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

from motor.core.camera_capture_profile import (  # noqa: E402
    ABSENT_FRAME_AGE_S,
    ALL_PROFILES,
    MIN_EVENTS,
    MIN_FACES,
    MIN_WINDOW_S,
    PROFILE_DESCRIPTIONS,
    PROFILE_ESTANDAR,
    GLOBAL_POLICY_VERSION,
    CameraStats,
    apply_profiles,
    decide_profile,
    default_overrides,
    get_profile_entry,
    global_policy,
    load_profiles,
    profiles_path,
    propose_profile,
    revert_all,
    revert_profile,
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        try:
            from motor.core.env import load_env
            raw = load_env(None).get(name)
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _sort_key(cam: CameraStats) -> tuple:
    def _n(x: str) -> tuple:
        return (0, int(x)) if str(x).isdigit() else (1, str(x))
    return (_n(cam.local_id), _n(cam.camera_id), cam.key)


def _stats_from_item(item, *, key: str | None = None,
                     now: float | None = None) -> CameraStats:
    if isinstance(item, CameraStats):
        return item
    data = dict(item) if isinstance(item, dict) else {}
    if key and not (data.get("camera_id") or data.get("id")):
        if ":" in str(key):
            loc, cam = str(key).split(":", 1)
            data.setdefault("local_id", loc)
            data.setdefault("camera_id", cam)
        else:
            data.setdefault("camera_id", str(key))
    # Si el fixture trae stats anidados, se usan esos agregados.
    if isinstance(data.get("stats"), dict):
        nested = dict(data["stats"])
        for k in ("local_id", "camera_id", "id"):
            if k in data and k not in nested:
                nested[k] = data[k]
        data = nested
    return CameraStats.from_dict(data, now=now)


def load_stats_input(path: str, *, now: float | None = None
                     ) -> list[CameraStats]:
    """Carga un JSON de agregados (lista o dict con cameras/stats)."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return []
    return _stats_from_json(data, now=now)


def _stats_from_json(data, *, now: float | None = None) -> list[CameraStats]:
    out: list[CameraStats] = []
    if isinstance(data, list):
        for i, item in enumerate(data):
            if isinstance(item, CameraStats):
                out.append(item)
            elif isinstance(item, dict):
                out.append(_stats_from_item(item, now=now))
            else:
                out.append(CameraStats(camera_id=f"item:{i}", faces_n=0,
                                       events=0, window_s=0.0))
        return out
    if isinstance(data, dict):
        for key in ("cameras", "stats", "agregados", "camera_stats"):
            if key in data and isinstance(data.get(key), (list, dict)):
                return _stats_from_json(data.get(key), now=now)
        # dict keyed por cámara ("14", "1:14", ...)
        looks_map = all(isinstance(v, dict) for v in data.values()) and bool(data)
        if looks_map:
            for key, val in data.items():
                if str(key).startswith("_"):
                    continue
                out.append(_stats_from_item(val, key=str(key), now=now))
            return out
        if data:
            out.append(_stats_from_item(data, now=now))
    return out


def _as_int(v, default=0) -> int:
    try:
        if v is None or isinstance(v, bool):
            return default
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _as_float(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def collect_stats_from_status(paths) -> list[CameraStats]:
    """Lee status JSON del stream (solo lectura) y extrae agregados por cámara.

    Tolera estructuras parciales; los campos ausentes quedan en None/0 y la
    cámara se marcará ``insuficiente`` en el informe (nunca se inventan datos).
    """
    out: list[CameraStats] = []
    for path in paths or []:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        local = str(data.get("local_id") or data.get("local") or (
            "3" if "viavalentia" in str(path) else "1"))
        window_s = float(data.get("elapsed_s") or data.get("elapsed") or 0.0)
        cams = data.get("cameras")
        items = []
        if isinstance(cams, list):
            for c in cams:
                if isinstance(c, dict):
                    items.append((str(c.get("camera_id")
                                      or c.get("id") or c.get("cam") or ""), c))
        elif isinstance(cams, dict):
            for k, c in cams.items():
                if isinstance(c, dict):
                    items.append((str(c.get("camera_id")
                                      or c.get("id") or k), c))
        expected = data.get("expected_cameras") or data.get("camaras_esperadas")
        if isinstance(expected, list):
            for cam in expected:
                if not any(cid == str(cam) for cid, _ in items):
                    items.append((str(cam), {"present": False}))
        for cid, c in items:
            if not cid:
                continue
            errcats = c.get("errors_by_category") or {}
            if not isinstance(errcats, dict):
                errcats = {}
            read_fail = _as_int(c.get("read_failures"))
            if read_fail == 0:
                read_fail = (_as_int(errcats.get("read_timeout"))
                             + _as_int(errcats.get("empty_read")))
            decode_err = _as_int(c.get("decode_errors"))
            if decode_err == 0:
                decode_err = (_as_int(errcats.get("decode_error"))
                              + _as_int(errcats.get("hevc_split_nal"))
                              + _as_int(errcats.get("rtp_sequence")))
            stream_profile = c.get("stream_profile")
            subtype = c.get("stream_subtype")
            resolution = c.get("resolution")
            if isinstance(stream_profile, dict):
                if subtype is None:
                    subtype = stream_profile.get("subtype")
                if resolution is None and stream_profile.get("width"):
                    resolution = (stream_profile.get("width"),
                                  stream_profile.get("height"))
            data_cam = {
                "local_id": local,
                "camera_id": cid,
                "window_s": window_s,
                "events": _as_int(c.get("events")
                                  if c.get("events") is not None
                                  else c.get("events_total", 0)),
                "faces_n": _as_int(c.get("faces_n")
                                   if c.get("faces_n") is not None
                                   else c.get("faces", c.get("n_faces", 0))),
                "face_sizes_px": c.get("face_sizes_px") or [],
                "face_side_p50": c.get("face_side_p50"),
                "face_side_p90": c.get("face_side_p90"),
                "sharpness_p50": c.get("sharpness_p50"),
                "day_faces": _as_int(c.get("day_faces")),
                "night_faces": _as_int(c.get("night_faces")),
                "day_side_p50": c.get("day_side_p50"),
                "night_side_p50": c.get("night_side_p50"),
                "reconnects": _as_int(c.get("reconnects")
                                      if c.get("reconnects") is not None
                                      else c.get("reconnect_count", 0)),
                "decode_errors": decode_err,
                "read_failures": read_fail,
                "open_failures": _as_int(c.get("open_failures")),
                "fps_processed": (c.get("fps_processed")
                                  if c.get("fps_processed") is not None
                                  else c.get("processed_fps_60s")),
                "stream_subtype": subtype,
                "resolution": resolution,
                "coverage": c.get("coverage"),
                "hq_available": c.get("hq_available"),
                "frames_read": c.get("frames_read"),
                "frames_per_event": c.get("frames_per_event"),
                "luminance_mean": c.get("luminance_mean"),
                "open_ms_p50": c.get("open_ms_p50"),
                "cpu_est_pct": c.get("cpu_est_pct"),
                "zones_ready": c.get("zones_ready"),
                "last_frame_age_s": (c.get("last_frame_age_s")
                                     if c.get("last_frame_age_s") is not None
                                     else c.get("frame_age_s")),
                "present": bool(c.get("present", True)),
            }
            try:
                out.append(CameraStats.from_dict(data_cam))
            except Exception:  # noqa: BLE001
                out.append(CameraStats(local_id=local, camera_id=cid,
                                       present=bool(c.get("present", True))))
    return out


def _normalize_coverage(value) -> float | None:
    v = _as_float(value)
    if v is None:
        return None
    if v > 1.0 and v <= 100.0:
        v = v / 100.0
    return max(0.0, min(1.0, v))


def observed_inputs(stats: CameraStats) -> dict:
    """Entradas observadas por cámara (solo agregados; política global)."""
    return {
        "local_id": str(stats.local_id),
        "camera_id": str(stats.camera_id),
        "window_s": round(float(stats.window_s or 0.0), 3),
        "present": bool(stats.present),
        "events": int(stats.events),
        "faces_n": int(stats.faces_n),
        "face_side_p50": stats.face_side_p50,
        "face_side_p90": stats.face_side_p90,
        "sharpness_p50": stats.sharpness_p50,
        "day_faces": int(stats.day_faces),
        "night_faces": int(stats.night_faces),
        "day_side_p50": stats.day_side_p50,
        "night_side_p50": stats.night_side_p50,
        "luminance_mean": stats.luminance_mean,
        "fps_processed": stats.fps_processed,
        "frames_read": stats.frames_read,
        "frames_per_event": stats.frames_per_event,
        "reconnects": int(stats.reconnects),
        "decode_errors": int(stats.decode_errors),
        "read_failures": int(stats.read_failures),
        "open_failures": int(stats.open_failures),
        "failed_captures": int(stats.failed_captures),
        "last_frame_age_s": stats.last_frame_age_s,
        "resolution": (list(stats.resolution) if stats.resolution
                       else None),
        "stream_subtype": stats.stream_subtype,
        "coverage": stats.coverage,
        "hq_available": stats.hq_available,
        "motion_events_per_h": stats.motion_events_per_h,
        "zones_n": stats.zones_n,
        "zones_ready": stats.zones_ready,
        "open_ms_p50": stats.open_ms_p50,
        "cpu_est_pct": stats.cpu_est_pct,
    }


def build_report(stats_list, *, now: float | None = None,
                 previous_profiles: dict | None = None,
                 title: str = "Informe de captura por cámara (F12)") -> dict:
    """Construye el informe JSON determinista (solo agregados)."""
    prev = previous_profiles or {}
    cams: list[CameraStats] = []
    for i, raw in enumerate(stats_list or ()):
        try:
            if isinstance(raw, CameraStats):
                cams.append(raw)
            elif isinstance(raw, dict):
                cams.append(_stats_from_item(raw, now=now))
            else:
                cams.append(CameraStats(camera_id=f"item:{i}", present=False))
        except Exception:  # noqa: BLE001
            cams.append(CameraStats(camera_id=f"item:{i}", present=False))
    cams.sort(key=_sort_key)
    cameras_out = []
    risk_lists: dict[str, list] = {
        "baja_cobertura": [],
        "escasa_resolucion_facial": [],
        "datos_insuficientes": [],
        "sin_fotogramas_recientes": [],
        "ausentes": [],
        "inestables": [],
        "alto_transito": [],
        "bajo_transito": [],
        "movimiento_rapido": [],
        "posible_oscura": [],
        "cercana": [],
        "lejana": [],
    }
    profile_counts: dict[str, int] = {p: 0 for p in ALL_PROFILES}
    status_counts = {"ok": 0, "insuficiente": 0, "ausente": 0}
    for stats in cams:
        try:
            old = get_profile_entry(prev, stats.camera_id, stats.local_id)
            dec = decide_profile(stats, previous=old, now=now)
            dec_dict = dec.to_dict()
        except Exception:  # noqa: BLE001 — fail-safe
            dec_dict = propose_profile(
                CameraStats(camera_id=stats.camera_id, local_id=stats.local_id,
                            present=False), now=now).to_dict()
        prof = dec_dict.get("profile", PROFILE_ESTANDAR)
        profile_counts[prof] = profile_counts.get(prof, 0) + 1
        absent = bool(stats.absent)
        status = ("ausente" if absent else
                  "insuficiente" if dec_dict.get("insufficient_data") else "ok")
        status_counts[status] = status_counts.get(status, 0) + 1
        coverage = _normalize_coverage(stats.coverage)
        low_cov = coverage is not None and coverage < 0.20
        low_res = (stats.face_side_p50 is not None
                   and float(stats.face_side_p50) < 40.0)
        no_recent = (stats.last_frame_age_s is not None
                     and float(stats.last_frame_age_s) > ABSENT_FRAME_AGE_S)
        signatures = dec_dict.get("signals") or {}
        ratio_nd = None
        if (stats.day_side_p50 is not None
                and stats.night_side_p50 is not None
                and float(stats.day_side_p50) > 0):
            ratio_nd = float(stats.night_side_p50) / float(
                stats.day_side_p50)
        if coverage is not None:
            stats.coverage = coverage
        cam_row = {
            "key": stats.key,
            "local_id": str(stats.local_id),
            "camera_id": str(stats.camera_id),
            "status": status,
            "present": bool(stats.present),
            "absent": absent,
            "insufficient_data": bool(dec_dict.get("insufficient_data")),
            "profile": prof,
            "confidence": dec_dict.get("confidence", 0.0),
            "overrides": dict(dec_dict.get("overrides") or {}),
            "reasons": list(dec_dict.get("reasons") or []),
            "within_bounds": bool(dec_dict.get("within_bounds", True)),
            "previous": copy.deepcopy(dec_dict.get("previous")),
            "window": copy.deepcopy(dec_dict.get("window") or {}),
            "day_night": copy.deepcopy(dec_dict.get("day_night") or {}),
            "signals": dict(signatures),
            "decision": dec_dict,
            "stats": stats.to_dict(),
            "policy_version": GLOBAL_POLICY_VERSION,
            "inputs_observed": observed_inputs(stats),
            "overrides_enabled": False,
            "risk": {
                "baja_cobertura": bool(low_cov),
                "escasa_resolucion_facial": bool(low_res),
                "sin_fotogramas_recientes": bool(no_recent),
                "ausente": absent,
                "insuficiente": bool(dec_dict.get("insufficient_data")),
                "night_day_ratio": (round(ratio_nd, 3)
                                    if ratio_nd is not None else None),
            },
        }
        cameras_out.append(cam_row)
        if low_cov:
            risk_lists["baja_cobertura"].append(stats.key)
        if low_res:
            risk_lists["escasa_resolucion_facial"].append(stats.key)
        if dec_dict.get("insufficient_data"):
            risk_lists["datos_insuficientes"].append(stats.key)
        if no_recent:
            risk_lists["sin_fotogramas_recientes"].append(stats.key)
        if absent:
            risk_lists["ausentes"].append(stats.key)
        if signatures.get("inestable"):
            risk_lists["inestables"].append(stats.key)
        if signatures.get("alto_transito"):
            risk_lists["alto_transito"].append(stats.key)
        if signatures.get("bajo_transito"):
            risk_lists["bajo_transito"].append(stats.key)
        if signatures.get("movimiento_rapido"):
            risk_lists["movimiento_rapido"].append(stats.key)
        if signatures.get("oscura") or (ratio_nd is not None
                                        and ratio_nd < 0.7):
            risk_lists["posible_oscura"].append(stats.key)
        if signatures.get("cercana"):
            risk_lists["cercana"].append(stats.key)
        if signatures.get("lejana"):
            risk_lists["lejana"].append(stats.key)

    summary = {
        "n_cameras": len(cameras_out),
        "presentes": status_counts["ok"] + status_counts["insuficiente"],
        "ok": status_counts["ok"],
        "insuficientes": status_counts["insuficiente"],
        "ausentes": status_counts["ausente"],
        "por_perfil": profile_counts,
        "baja_cobertura": len(risk_lists["baja_cobertura"]),
        "escasa_resolucion_facial": len(risk_lists["escasa_resolucion_facial"]),
        "sin_fotogramas_recientes": len(
            risk_lists["sin_fotogramas_recientes"]),
        "inestables": len(risk_lists["inestables"]),
        "posible_oscura": len(risk_lists["posible_oscura"]),
    }
    return {
        "title": title,
        "generated_ts": float(now) if now is not None else 0.0,
        "policy_version": GLOBAL_POLICY_VERSION,
        "global_policy": global_policy(),
        "n_cameras": len(cameras_out),
        "summary": summary,
        "risk_lists": {k: sorted(set(v)) for k, v in risk_lists.items()},
        "profiles": {
            p: {"description": PROFILE_DESCRIPTIONS.get(p, ""),
                "default_overrides": {},
                "diagnostic_overrides": default_overrides(p),
                "overrides_enabled": False}
            for p in ALL_PROFILES
        },
        "cameras": cameras_out,
        "privacy": "solo_agregados",
    }


generar_informe = build_report


def render_markdown(report: dict) -> str:
    """Renderiza el informe JSON como Markdown legible por cámara."""
    lines: list[str] = []
    lines.append(f"# {report.get('title') or 'Informe de captura por cámara'}")
    lines.append("")
    s = report.get("summary") or {}
    gp = report.get("global_policy") or {}
    lines.append("## Política global única")
    lines.append(
        f"- Versión: **{report.get('policy_version', GLOBAL_POLICY_VERSION)}**"
        f" · overrides efectivos: **{bool(gp.get('overrides_enabled', False))}**"
        f" · fallback seguro: **{gp.get('safe_fallback_profile', PROFILE_ESTANDAR)}**")
    lines.append("")
    lines.append("## Resumen")
    lines.append(
        f"- Cámaras: **{s.get('n_cameras', 0)}** "
        f"(ok={s.get('ok', 0)}, insuficientes={s.get('insuficientes', 0)}, "
        f"ausentes={s.get('ausentes', 0)})")
    lines.append(
        f"- Riesgos: baja cobertura={s.get('baja_cobertura', 0)}, "
        f"escasa resolución facial={s.get('escasa_resolucion_facial', 0)}, "
        f"sin fotogramas recientes={s.get('sin_fotogramas_recientes', 0)}, "
        f"inestables={s.get('inestables', 0)}, "
        f"posible oscura={s.get('posible_oscura', 0)}")
    por = s.get("por_perfil") or {}
    lines.append("- Perfiles: " + ", ".join(
        f"{k}={v}" for k, v in por.items() if v))
    lines.append("")
    lines.append("## Perfiles por cámara")
    lines.append(
        "| Local | Cám | Estado | Perfil | Conf | Overrides | Cobertura | "
        "Lado p50 | Rostro n | Eventos | Motivos |")
    lines.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---|")
    for cam in report.get("cameras") or []:
        st = cam.get("stats") or {}
        cov = st.get("coverage")
        cov_s = f"{100.0 * float(cov):.1f}%" if cov is not None else "-"
        p50 = st.get("face_side_p50")
        ov = cam.get("overrides") or {}
        ov_s = (", ".join(f"{k}={v}" for k, v in sorted(ov.items()))
                if ov else "-")
        reasons = "; ".join(cam.get("reasons") or [])
        lines.append(
            f"| {cam.get('local_id')} | {cam.get('camera_id')} | "
            f"{cam.get('status')} | {cam.get('profile')} | "
            f"{float(cam.get('confidence') or 0.0):.2f} | {ov_s} | {cov_s} | "
            f"{'-' if p50 is None else f'{float(p50):.1f}'} | "
            f"{st.get('faces_n', 0)} | {st.get('events', 0)} | {reasons} |")
    rl = report.get("risk_lists") or {}
    lines.append("")
    lines.append("## Listados de riesgo")
    for key, label in (
            ("baja_cobertura", "Baja cobertura (<20 %)"),
            ("escasa_resolucion_facial", "Escasa resolución facial (p50 < 40 px)"),
            ("datos_insuficientes", "Datos insuficientes"),
            ("sin_fotogramas_recientes", "Sin fotogramas recientes"),
            ("ausentes", "Ausentes"),
            ("inestables", "Inestables"),
            ("alto_transito", "Alto tránsito"),
            ("bajo_transito", "Bajo tránsito"),
            ("movimiento_rapido", "Movimiento rápido"),
            ("posible_oscura", "Posible oscura (hipótesis)"),
    ):
        vals = rl.get(key) or []
        lines.append(f"- **{label}** ({len(vals)}): "
                     + (", ".join(str(v) for v in vals) if vals else "ninguna"))
    lines.append("")
    lines.append("## Perfiles de funcionamiento")
    for prof, info in (report.get("profiles") or {}).items():
        lines.append(f"- **{prof}**: {info.get('description', '')}")
    lines.append("")
    lines.append("_Solo agregados por cámara._")
    return "\n".join(lines) + "\n"


def _write_outputs(report: dict, out_dir: str, *, want_json: bool,
                   want_md: bool) -> None:
    os.makedirs(out_dir, exist_ok=True)
    if want_json:
        with open(os.path.join(out_dir, "camera_capture_report.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True,
                      ensure_ascii=False)
            fh.write("\n")
    if want_md:
        with open(os.path.join(out_dir, "camera_capture_report.md"), "w",
                  encoding="utf-8") as fh:
            fh.write(render_markdown(report))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Informe de captura por cámara + perfiles propuestos (F12)")
    ap.add_argument("--ruta", default=RAIZ,
                    help="raíz del proyecto (perfiles/status; defecto repo)")
    ap.add_argument("--input", default=None,
                    help="JSON de agregados por cámara (fixture/salida externa)")
    ap.add_argument("--status-file", action="append", default=[],
                    help="status JSON del stream (se puede repetir)")
    ap.add_argument("--json", action="store_true", help="salida JSON")
    ap.add_argument("--md", action="store_true", help="salida Markdown")
    ap.add_argument("--format", choices=("json", "md", "both"), default=None)
    ap.add_argument("--out-dir", default=None,
                    help="si se indica, escribe camera_capture_report.{json,md}")
    ap.add_argument("--now", type=float, default=None,
                    help="instante inyectado (determinismo)")
    ap.add_argument("--profiles-file", default=None,
                    help="ruta alternativa de camera_profiles.json")
    ap.add_argument("--apply", action="store_true",
                    help="aplica/persiste perfiles (requiere flag explícito)")
    ap.add_argument("--dry-run", action="store_true",
                    help="con --apply: muestra cambios sin escribir")
    ap.add_argument("--revert", default=None,
                    help="restaura perfil anterior: <cam> o 'all'")
    ap.add_argument("--luminance-threshold", type=float, default=60.0)
    args = ap.parse_args(argv)

    if args.input:
        stats = load_stats_input(args.input, now=args.now)
    elif args.status_file:
        stats = collect_stats_from_status(args.status_file)
    else:
        default_paths = [
            os.path.join(args.ruta, "motor", "logs", "stream_status.json"),
            os.path.join(args.ruta, "motor", "logs",
                         "stream_status_viavalentia.json"),
        ]
        stats = collect_stats_from_status(
            [p for p in default_paths if os.path.isfile(p)])

    profiles_rel = args.profiles_file
    prev = load_profiles(args.ruta, path=profiles_rel)
    report = build_report(stats, now=args.now, previous_profiles=prev)

    if args.revert:
        if str(args.revert).lower() == "all":
            rev = revert_all(args.ruta, path=profiles_rel, now=args.now)
        else:
            rev = revert_profile(args.ruta, str(args.revert),
                                 path=profiles_rel, now=args.now)
        report["revert"] = rev

    apply_requested = bool(args.apply or _env_bool(
        "RF_CAPTURE_PROFILE_APPLY", False))
    if apply_requested:
        if args.dry_run:
            res = apply_profiles(args.ruta, stats, now=args.now,
                                 write=False, dry_run=True,
                                 path=profiles_rel)
            report["apply"] = {
                "requested": True, "dry_run": True,
                "written": bool(res.get("written")),
                "changed": list(res.get("changed") or []),
                "policy_version": GLOBAL_POLICY_VERSION,
                "overrides_enabled": False,
                "profiles_file": profiles_path(args.ruta, profiles_rel),
            }
        else:
            res = apply_profiles(args.ruta, stats, now=args.now,
                                 write=True, dry_run=False,
                                 path=profiles_rel)
            report["apply"] = {
                "requested": True, "dry_run": False,
                "written": bool(res.get("written")),
                "changed": list(res.get("changed") or []),
                "policy_version": GLOBAL_POLICY_VERSION,
                "overrides_enabled": False,
                "profiles_file": profiles_path(args.ruta, profiles_rel),
            }
    else:
        report["apply"] = {"requested": False, "dry_run": True,
                           "written": False}

    fmt = args.format
    if fmt is None:
        if args.json and args.md:
            fmt = "both"
        elif args.md:
            fmt = "md"
        elif args.json:
            fmt = "json"
        else:
            fmt = "md"
    want_json = fmt in ("json", "both")
    want_md = fmt in ("md", "both")
    if args.out_dir:
        _write_outputs(report, args.out_dir, want_json=want_json,
                       want_md=want_md)
    else:
        if want_json:
            sys.stdout.write(json.dumps(report, sort_keys=True,
                                        ensure_ascii=False) + "\n")
        if want_md:
            sys.stdout.write(render_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
