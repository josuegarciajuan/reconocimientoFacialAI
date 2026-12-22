"""Servicio de runtime en el laboratorio y validacion autoritativa de LAT-01.

Piezas (COR-01..COR-04):

* ``CameraResolver``  - registro de fuentes por instancia (RF/Ojos). El cliente
  pide una IDENTIDAD de camara; el servidor resuelve la URL interna, firma el
  token y nunca devuelve URLs ni secretos al navegador. Cada instancia tiene
  su propio origen: la misma ID numerica en RF y en Ojos son camaras distintas.
* ``RuntimeRegistry`` - registro autoritativo de sesiones del runtime con la
  cadena completa de evidencia (metricas del runtime, fotogramas distribuidos,
  confirmaciones de presentacion del consumidor, calibracion fisica).
* ``RuntimeService``  - crea/detiene sesiones del motor ``josvision_runtime``
  (import perezoso), con transporte WebSocket JVR1 interno servido al navegador
  a traves del proxy de la propia UI de laboratorio. Un proveedor real no
  disponible es un ERROR explicito: nunca hay fallback silencioso al simulado.
* ``validate_lat01_attempt`` - revalidacion completa en servidor: recalcula las
  condiciones criticas a partir de las metricas (no confia en un booleano
  ``profile_satisfied``), comprueba tipos/valores finitos/rangos, cobertura,
  latencia fisica dentro del umbral del perfil, camara/revision/perfil exactos.
* ``make_physical_calibration`` / ``validate_physical_calibration`` - evidencia
  de calibracion fisica externa (no se fabrica en esta ejecucion; se acepta y
  valida cuando exista, con integridad, camara, perfil y revision ligados).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Optional

SCHEMA = "josvision.realtime-registry/1"

LAT01_MIN_SAMPLES = 20
LAT01_MIN_PRESENTED = 20
LAT01_MIN_DURATION_S = 10.0
PHYS_MIN_SAMPLES = 20
PHYS_MAX_AGE_DAYS = 90.0
REAL_SOURCE_KINDS = {"mjpeg_http", "rtsp", "rtsp_ffmpeg", "usb", "file_video", "snapshot"}
# Unicas razones del veredicto de perfil que una calibracion fisica valida cubre.
TIMING_ONLY_VERDICT_REASONS = {"source_timing_unknown", "not_measured:source_timing_known"}
BLOCKING_DIAGNOSTICS = {
    "SOURCE_FPS_TOO_LOW", "SOURCE_STALLED", "INFERENCE_TOO_SLOW", "INFERENCE_OVERLOAD",
    "TRANSPORT_TOO_SLOW", "RENDER_TOO_SLOW", "FRAME_RESULT_MISMATCH",
    "LATENCY_ACCUMULATING", "LATENCY_TOO_HIGH", "TEMPORAL_COVERAGE_INSUFFICIENT",
    "PROFILE_NOT_SATISFIED", "DECODER_TOO_SLOW",
}
# Diagnostico que bloquea la certificacion si el perfil exige tiempo real
CERTIFYING_DIAGNOSTICS = {"SOURCE_TIMING_UNKNOWN", "SOURCE_STALLED"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _finite(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(float(v)))


def _num(v) -> Optional[float]:
    """Numero finito o None. Rechaza bool, cadenas, NaN, infinito."""
    return float(v) if _finite(v) else None


def _pos_int(v) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not math.isfinite(float(v)) or float(v) != int(v) or int(v) < 0:
        return None
    return int(v)


def _canonical_sha256(obj: dict) -> str:
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _parse_iso(ts) -> Optional[float]:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        s = ts.replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------
# Calibracion fisica externa (integrada, no fabricada)
# --------------------------------------------------------------------------

PHYSICAL_CALIBRATION_METHODS = (
    "flash_external_camera", "external_high_speed_camera", "screen_loopback_flash",
)
SCREEN_LOOPBACK_METHOD = "screen_loopback_flash"
SCREEN_LOOPBACK_SOURCE = "screen_loopback_measurement"
EXTERNAL_CALIBRATION_SOURCE = "external_calibration"
DISPLAY_REFRESH_MIN_MS = 4.0
DISPLAY_REFRESH_MAX_MS = 100.0
SCREEN_LOOPBACK_MAX_LATENCY_MS = 5000.0


def _percentile_nearest(sorted_values: list[float], p: float) -> float:
    """Percentil por rango mas cercano (misma convencion que diagnostics.summarize)."""
    p = min(100.0, max(0.0, float(p)))
    i = math.ceil((p / 100.0) * len(sorted_values)) - 1
    i = min(len(sorted_values) - 1, max(0, i))
    return sorted_values[i]


def make_physical_calibration(*, camera: dict, profile: dict, revision: str,
                              p95_ms: float, p99_ms: float, p50_ms: float,
                              samples: int, uncertainty_ms: float,
                              method: str = "flash_external_camera",
                              calibrated_at: Optional[str] = None,
                              operator_reference: str = "",
                              display_refresh_ms: Optional[float] = None,
                              source: str = EXTERNAL_CALIBRATION_SOURCE) -> dict:
    """Construye (en pruebas/fixtures) una evidencia de calibracion FISICA.

    La calibracion externa (camara de alta velocidad) usa ``source``
    ``external_calibration``; el metodo en bucle con la propia pantalla usa
    ``screen_loopback_flash`` / ``screen_loopback_measurement``. Se incluye un
    sello de integridad sobre los campos para detectar alteraciones.
    """
    body = {
        "schema": "josvision.physical-calibration/1",
        "status": "measured",
        "source": str(source or EXTERNAL_CALIBRATION_SOURCE),
        "method": method,
        "camera": {k: str((camera or {}).get(k, "")) for k in ("source", "instance", "id")},
        "profile": {"id": str((profile or {}).get("id", "")),
                    "version": str((profile or {}).get("version", ""))},
        "revision": str(revision or ""),
        "p50_ms": p50_ms, "p95_ms": p95_ms, "p99_ms": p99_ms,
        "samples": samples, "uncertainty_ms": uncertainty_ms,
        "display_refresh_ms": display_refresh_ms,
        "calibrated_at": calibrated_at or _now_iso(),
        "operator_reference": str(operator_reference or ""),
        "browser_confirmation_is_not_physical": True,
    }
    body["integrity"] = {"alg": "sha256", "value": _canonical_sha256(body)}
    return body


def make_screen_loopback_calibration(
        pairs_ms: list[tuple[float, float]], *, camera: dict, profile: dict,
        revision: str, display_refresh_ms: float,
        operator_reference: str = "", calibrated_at: Optional[str] = None) -> dict:
    """Construye la calibracion fisica ``screen_loopback_flash`` desde pares
    ``(t_flash_ms, t_seen_ms)`` medidos en bucle con una sola pantalla.

    Cada latencia es ``t_seen_ms - t_flash_ms``. Los pares con relojes no finitos
    o latencia fuera de ``[0, 5000] ms`` se descartan y se cuentan; si quedan
    menos de ``PHYS_MIN_SAMPLES`` (20) validos se lanza ``ValueError``.
    """
    refresh = _num(display_refresh_ms)
    if refresh is None:
        raise ValueError("display_refresh_ms debe ser un numero finito")
    if not isinstance(pairs_ms, (list, tuple)):
        raise ValueError("pairs_ms debe ser una lista de pares (t_flash_ms, t_seen_ms)")
    lats: list[float] = []
    invalid = 0
    for pair in pairs_ms:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            invalid += 1
            continue
        t_flash = _num(pair[0])
        t_seen = _num(pair[1])
        if t_flash is None or t_seen is None:
            invalid += 1
            continue
        lat = t_seen - t_flash
        if not math.isfinite(lat) or lat < 0 or lat > SCREEN_LOOPBACK_MAX_LATENCY_MS:
            invalid += 1
            continue
        lats.append(float(lat))
    if len(lats) < PHYS_MIN_SAMPLES:
        raise ValueError(
            f"pares validos insuficientes: {len(lats)} validos, {invalid} invalidos "
            f"(minimo {PHYS_MIN_SAMPLES})")
    lats.sort()
    p50 = round(_percentile_nearest(lats, 50), 3)
    p95 = round(_percentile_nearest(lats, 95), 3)
    p99 = round(_percentile_nearest(lats, 99), 3)
    uncertainty_ms = max(float(refresh), 0.0)
    return make_physical_calibration(
        camera=camera, profile=profile, revision=revision,
        p50_ms=p50, p95_ms=p95, p99_ms=p99, samples=len(lats),
        uncertainty_ms=uncertainty_ms, method=SCREEN_LOOPBACK_METHOD,
        calibrated_at=calibrated_at, operator_reference=operator_reference,
        display_refresh_ms=float(refresh), source=SCREEN_LOOPBACK_SOURCE,
    )


def validate_physical_calibration(cal: Optional[dict], *, camera: dict,
                                  profile: dict, expected_revision: str,
                                  now_s: Optional[float] = None) -> dict:
    """Valida una calibracion fisica contra camara, perfil, revision y umbrales.

    Metodos externos exigen ``source=external_calibration``; el metodo en bucle
    ``screen_loopback_flash`` exige ``source=screen_loopback_measurement``,
    ``display_refresh_ms`` finito en ``[4, 100]`` e ``uncertainty_ms`` al menos
    el periodo de refresco de la pantalla.

    Devuelve ``{"ok": bool, "reasons": [...], "p95_ms": float|None}``.
    """
    reasons: list[str] = []
    if not isinstance(cal, dict) or cal.get("status") != "measured":
        return {"ok": False, "reasons": ["physical_latency_not_measured"], "p95_ms": None}
    method = cal.get("method")
    source = cal.get("source")
    if method not in PHYSICAL_CALIBRATION_METHODS:
        reasons.append("physical_method_invalid")
    if method == SCREEN_LOOPBACK_METHOD:
        if source != SCREEN_LOOPBACK_SOURCE:
            reasons.append("physical_latency_not_external")
    elif source != EXTERNAL_CALIBRATION_SOURCE:
        reasons.append("physical_latency_not_external")
    # integridad
    integrity = cal.get("integrity")
    if not isinstance(integrity, dict) or integrity.get("alg") != "sha256":
        reasons.append("physical_integrity_missing")
    else:
        body = {k: v for k, v in cal.items() if k != "integrity"}
        if integrity.get("value") != _canonical_sha256(body):
            reasons.append("physical_integrity_mismatch")
    # camara / perfil / revision EXACTOS (T-COR01-23, T-COR01-28, T-COR01-29)
    cal_cam = cal.get("camera") or {}
    if not all(str(cal_cam.get(k, "")) == str((camera or {}).get(k, "")) for k in
               ("source", "instance", "id")) or not cal_cam.get("id"):
        reasons.append("physical_camera_mismatch")
    cal_prof = cal.get("profile") or {}
    if (str(cal_prof.get("id", "")) != str((profile or {}).get("id", ""))
            or str(cal_prof.get("version", "")) != str((profile or {}).get("version", ""))):
        reasons.append("physical_profile_mismatch")
    if expected_revision and str(cal.get("revision", "")) != str(expected_revision):
        reasons.append("physical_revision_mismatch")
    # valores finitos y rangos (T-COR01-13..T-COR01-19)
    p95 = _num(cal.get("p95_ms"))
    p99 = _num(cal.get("p99_ms"))
    p50 = _num(cal.get("p50_ms"))
    unc = _num(cal.get("uncertainty_ms"))
    samples = _pos_int(cal.get("samples"))
    if p95 is None or p95 < 0:
        reasons.append("physical_p95_invalid")
    if p99 is None or p99 < 0:
        reasons.append("physical_p99_invalid")
    if p50 is None or p50 < 0:
        reasons.append("physical_p50_invalid")
    if unc is None or unc < 0:
        reasons.append("physical_uncertainty_invalid")
    if method == SCREEN_LOOPBACK_METHOD:
        refresh = _num(cal.get("display_refresh_ms"))
        if refresh is None or refresh < DISPLAY_REFRESH_MIN_MS or refresh > DISPLAY_REFRESH_MAX_MS:
            reasons.append("physical_display_refresh_invalid")
        elif unc is not None and unc >= 0 and unc < refresh:
            if "physical_uncertainty_invalid" not in reasons:
                reasons.append("physical_uncertainty_invalid")
    if samples is None or samples < PHYS_MIN_SAMPLES:
        reasons.append("physical_samples_insufficient")
    if p50 is not None and p95 is not None and p99 is not None and not (p50 <= p95 <= p99):
        reasons.append("physical_percentiles_inconsistent")
    max_p95 = _num((profile or {}).get("max_p95_ms"))
    max_p99 = _num((profile or {}).get("max_p99_ms"))
    if max_p95 is None:
        reasons.append("physical_profile_threshold_unknown")
    elif p95 is not None and p95 > max_p95:
        reasons.append("physical_p95_exceeds_profile")
    if max_p99 is not None and p99 is not None and p99 > max_p99:
        reasons.append("physical_p99_exceeds_profile")
    cal_ts = _parse_iso(cal.get("calibrated_at"))
    if cal_ts is None:
        reasons.append("physical_calibrated_at_invalid")
    else:
        now = now_s if now_s is not None else time.time()
        age_days = (now - cal_ts) / 86400.0
        if age_days < -0.01 or age_days > PHYS_MAX_AGE_DAYS:
            reasons.append("physical_calibration_stale_or_future")
    return {"ok": not reasons, "reasons": reasons,
            "p95_ms": p95 if "physical_p95_invalid" not in reasons else None}


# --------------------------------------------------------------------------
# Registro de camaras por instancia (resolucion en servidor)
# --------------------------------------------------------------------------

class ProviderNotAvailableError(RuntimeError):
    """Proveedor real solicitado pero no disponible (sin fallback silencioso)."""

    code = "provider_unavailable"


# El registro de camaras vive en el paquete del runtime (reutilizable por el
# servicio autonomo). Se re-exporta aqui para la UI de laboratorio.
from josvision_runtime.cameras import CameraResolver, CameraSourceError  # noqa: E402,F401


# --------------------------------------------------------------------------
# Registro autoritativo de sesiones
# --------------------------------------------------------------------------

class RuntimeRegistry:
    """Registro en memoria de sesiones del runtime (autoritativo para el servidor)."""

    def __init__(self):
        self._lock = threading.RLock()
        self._sessions: dict[str, dict] = {}

    def register(self, record: dict) -> dict:
        sid = str(record.get("session_id") or ("rts-" + uuid.uuid4().hex[:12]))
        rec = dict(record)
        rec["session_id"] = sid
        rec.setdefault("created_at", _now_iso())
        rec.setdefault("closed", False)
        with self._lock:
            self._sessions[sid] = rec
            if len(self._sessions) > 128:
                for old in sorted(self._sessions, key=lambda k: self._sessions[k].get("created_at", ""))[:-128]:
                    self._sessions.pop(old, None)
        return dict(rec)

    def update(self, session_id: str, patch: dict) -> Optional[dict]:
        with self._lock:
            rec = self._sessions.get(session_id)
            if rec is None:
                return None
            rec.update(patch)
            rec["updated_at"] = _now_iso()
            return dict(rec)

    def get(self, session_id: str) -> Optional[dict]:
        with self._lock:
            rec = self._sessions.get(session_id)
            return dict(rec) if rec is not None else None

    def close(self, session_id: str) -> Optional[dict]:
        return self.update(session_id, {"closed": True, "closed_at": _now_iso()})

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(v) for v in self._sessions.values()]

    def set_physical_calibration(self, session_id: str, calibration: dict) -> Optional[dict]:
        return self.update(session_id, {"physical_latency": calibration})

    def summary(self, session_id: str) -> Optional[dict]:
        """Resumen sin secretos ni URLs para validar intentos y exportar."""
        rec = self.get(session_id)
        if rec is None:
            return None
        cam = rec.get("camera") or {}
        metrics = rec.get("metrics") or {}
        pres = rec.get("presentation") or {}
        counts = rec.get("counts") or {}
        return {
            "session_id": rec["session_id"],
            "runtime_id": rec.get("runtime_id"),
            "lease_id": rec.get("lease_id"),
            "scope": rec.get("scope"),
            "camera": {k: cam.get(k) for k in ("source", "instance", "id", "name")} if cam else None,
            "source_kind": rec.get("source_kind"),
            "source_real": bool(rec.get("source_real")),
            "provider": rec.get("provider") or {},
            "model": (rec.get("provider") or {}).get("model"),
            "model_hash": (rec.get("provider") or {}).get("model_hash"),
            "hardware": (rec.get("provider") or {}).get("hardware"),
            "profile": rec.get("profile") or {},
            "profile_id": (rec.get("profile") or {}).get("id"),
            "profile_version": (rec.get("profile") or {}).get("version"),
            "revision": rec.get("revision"),
            "metrics": metrics,
            "diagnostics": rec.get("diagnostics") or {},
            "coverage_state": rec.get("coverage_state"),
            "physical_latency": rec.get("physical_latency") or {"status": "SIN MEDIR"},
            "timing_known": rec.get("timing_known"),
            "presentation": pres,
            "visual_fps": pres.get("visual_fps"),
            "presented_frames": pres.get("frames_presented"),
            "counts": counts,
            "distributed_frames": counts.get("frames_distributed"),
            "published_frames": counts.get("frames_published"),
            "duration_s": rec.get("duration_s"),
            "created_at": rec.get("created_at"),
            "closed": bool(rec.get("closed")),
        }


# --------------------------------------------------------------------------
# Validacion LAT-01 (servidor)
# --------------------------------------------------------------------------

def validate_lat01_attempt(record: Optional[dict], *, expected_revision: str,
                           camera_ref: Optional[dict]) -> dict:
    """Reglas de elegibilidad de LAT-01 revalidadas en servidor.

    Todas las condiciones criticas se recalculan a partir de las metricas:
    ``metrics.profile_satisfied`` NO se acepta por si solo (T-COR01-22).
    """
    reasons: list[str] = []
    checks: dict = {}

    def check(name: str, ok: bool, reason: str) -> None:
        checks[name] = bool(ok)
        if not ok:
            reasons.append(reason)

    if record is None:
        return {"eligible": False, "reasons": ["runtime_session_missing"],
                "checks": {"session": False}, "blocking_diagnostics": [],
                "profile_version": None}

    # revision exacta
    check("revision",
          bool(expected_revision) and str(record.get("revision") or "") == str(expected_revision),
          "session_revision_mismatch")
    # camara exacta (ambito + instancia + id)
    cam = record.get("camera") or {}
    if camera_ref:
        same_camera = (all(str(cam.get(k, "")) == str(camera_ref.get(k, ""))
                           for k in ("source", "instance", "id"))
                       and bool(str(cam.get("id") or "")))
        check("camera", same_camera, "session_camera_mismatch")
    else:
        check("camera", False, "session_camera_mismatch")
    # fuente real
    source_kind = str(record.get("source_kind") or "")
    check("source_real",
          bool(record.get("source_real")) and source_kind in REAL_SOURCE_KINDS,
          "session_synthetic")
    # proveedor real (nunca simulado)
    provider = record.get("provider") or {}
    prov_name = str(provider.get("name") or "")
    check("provider_real",
          bool(provider.get("is_real")) and "simulat" not in prov_name.lower(),
          "provider_not_real")
    # perfil con umbrales
    profile = record.get("profile") or {}
    max_p95 = _num(profile.get("max_p95_ms"))
    max_p99 = _num(profile.get("max_p99_ms"))
    in_min = _num(profile.get("input_fps_min"))
    pe_min = _num(profile.get("perception_fps_min"))
    max_age = _num(profile.get("max_age_ms"))
    max_gap = _num(profile.get("max_gap_ms"))
    min_quality = _num(profile.get("min_quality"))
    check("profile_known",
          bool(profile.get("id")) and bool(profile.get("version")) and max_p95 is not None
          and in_min is not None and pe_min is not None,
          "profile_thresholds_unknown")
    # metricas: tipos, finitos, rangos
    metrics = record.get("metrics") or {}
    samples = _pos_int(metrics.get("samples"))
    p50 = _num(metrics.get("p50_ms"))
    p95 = _num(metrics.get("p95_ms"))
    p99 = _num(metrics.get("p99_ms"))
    input_fps = _num(metrics.get("input_fps"))
    analyzed_fps = _num(metrics.get("analyzed_fps"))
    visual_fps = _num(metrics.get("visual_fps"))
    age_ms = _num(metrics.get("max_age_ms"))
    gap_ms = _num(metrics.get("max_gap_ms"))
    quality = _num(metrics.get("quality"))
    mismatches = _pos_int(metrics.get("identity_mismatches"))
    expired_used = _pos_int(metrics.get("expired_used"))
    duration_s = _num(record.get("duration_s")) if _finite(record.get("duration_s")) \
        else _num(metrics.get("duration_s"))
    presented = _pos_int(metrics.get("presented_frames"))
    distributed = _pos_int(metrics.get("distributed_frames"))

    basic = (
        samples is not None and samples >= LAT01_MIN_SAMPLES
        and p50 is not None and p95 is not None and p99 is not None
        and 0 <= p50 <= p95 <= p99
        and input_fps is not None and analyzed_fps is not None
        and age_ms is not None and gap_ms is not None
        and quality is not None and mismatches is not None and expired_used is not None
    )
    check("evidence_sufficient", basic, "evidence_insufficient")
    check("evidence_valid",
          mismatches == 0 and expired_used == 0, "evidence_invalid")

    # duracion y muestra visual (T-COR01-08, T-COR01-20)
    check("duration",
          duration_s is not None and duration_s >= LAT01_MIN_DURATION_S,
          "duration_insufficient")
    check("visual_evidence",
          visual_fps is not None and visual_fps >= 0
          and presented is not None and presented >= LAT01_MIN_PRESENTED
          and distributed is not None and distributed > 0,
          "visual_fps_unknown")

    # umbrales del perfil RECALCULADOS (no se confia en profile_satisfied)
    thr_ok = (
        max_p95 is not None and p95 is not None and p95 <= max_p95
        and (max_p99 is None or (p99 is not None and p99 <= max_p99))
        and in_min is not None and input_fps is not None and input_fps >= in_min
        and pe_min is not None and analyzed_fps is not None and analyzed_fps >= pe_min
        and pe_min is not None and visual_fps is not None and visual_fps >= pe_min
        and (max_age is None or (age_ms is not None and age_ms <= max_age))
        and (max_gap is None or (gap_ms is not None and gap_ms <= max_gap))
        and (min_quality is None or (quality is not None and quality >= min_quality))
    )
    check("profile_thresholds", thr_ok, "profile_thresholds_not_met")

    # calibracion fisica valida (externa o en bucle con una sola pantalla)
    # (T-COR01-13..T-COR01-19, 23, 28, 29). Se calcula ANTES de los checks de
    # timing/perfil porque una calibracion fisica valida cubre source_timing_unknown.
    phys = record.get("physical_latency")
    cal = validate_physical_calibration(phys, camera=cam, profile=profile,
                                        expected_revision=str(record.get("revision") or ""))
    checks["physical_latency"] = cal["ok"]
    if not cal["ok"]:
        for r in cal["reasons"]:
            if r not in reasons:
                reasons.append(r)

    # si el perfil declara no satisfecho, no se acepta aunque los numeros parezcan OK;
    # excepcion: veredicto cuyas UNICAS razones son de timing y hay calibracion fisica valida.
    verdict = record.get("profile_verdict")
    verdict_reasons = verdict.get("reasons") if isinstance(verdict, dict) else None
    timing_only_verdict = (
        isinstance(verdict_reasons, list) and len(verdict_reasons) > 0
        and all(isinstance(r, str) and r in TIMING_ONLY_VERDICT_REASONS
                for r in verdict_reasons)
    )
    profile_covered = bool(cal["ok"]) and timing_only_verdict
    check("profile_declared", bool(metrics.get("profile_satisfied")) or profile_covered,
          "profile_not_satisfied")
    # coherencia entre el veredicto declarado y las metricas recalculadas
    check("profile_consistent",
          not (not thr_ok and bool(metrics.get("profile_satisfied"))),
          "profile_inconsistent")

    diag = record.get("diagnostics") or {}
    confirmed = set(diag.get("confirmed") or [])
    blocking = sorted(confirmed & BLOCKING_DIAGNOSTICS)
    checks["diagnostics"] = not blocking
    if blocking:
        reasons.append("diagnostics_blocking")
    check("coverage", record.get("coverage_state") == "OK", "coverage_not_ok")
    timing_covered = bool(cal["ok"]) and (
        not bool(record.get("timing_known")) or timing_only_verdict)
    checks["timing_covered_by_calibration"] = timing_covered  # informativo, no bloquea
    check("timing_known", bool(record.get("timing_known")) or bool(cal["ok"]),
          "source_timing_unknown")

    return {
        "eligible": not reasons,
        "reasons": reasons,
        "checks": checks,
        "blocking_diagnostics": blocking,
        "profile_version": profile.get("version"),
        "physical_p95_ms": cal.get("p95_ms"),
    }


# --------------------------------------------------------------------------
# Servicio de runtime del laboratorio
# --------------------------------------------------------------------------

class RuntimeUnavailableError(RuntimeError):
    """El servicio autonomo ``rf-josvision-runtime`` no responde en loopback."""

    code = "runtime_unavailable"


class RuntimeService:
    """Cliente loopback del servicio autonomo ``rf-josvision-runtime``.

    La UI de laboratorio NO aloja ningun motor: no crea ``CameraRuntimePool``,
    ni fuentes, ni proveedor/MediaPipe, ni ``TransportServer``. Solo consume la
    API de leases del servicio autonomo (``POST /v1/leases``,
    ``/heartbeat``, ``/ticket``, ``DELETE``) y mantiene un registro
    autoritativo (``RuntimeRegistry``) de las evidencias de sus propias leases
    para la validacion de LAT-01.

    * Solo se habla con loopback (``runtime_url`` por defecto
      ``http://127.0.0.1:8795``).
    * El cliente no dicta URLs de camara (salvo ``allow_explicit_sources`` para
      pruebas internas).
    * ``ws`` se proxiara en el servidor de la UI hacia el puerto de transporte
      autorizado por el servicio, nunca a un destino arbitrario.
    """

    def __init__(self, registry: RuntimeRegistry, *, repo_root: Optional[str] = None,
                 enabled: bool = False, mediapipe_model: Optional[str] = None,
                 revision: str = "", allow_loopback_urls: bool = True,
                 resolver: Optional[CameraResolver] = None,
                 allow_explicit_sources: bool = False,
                 runtime_url: Optional[str] = None,
                 request_timeout_s: float = 5.0,
                 token_window_s: Optional[int] = None,
                 transport_secret: Optional[str] = None,
                 consumers_ttl_s: Optional[float] = None,
                 startup_ttl_s: Optional[float] = None):
        self.registry = registry
        self.repo_root = repo_root
        self.enabled = bool(enabled)
        self.mediapipe_model = mediapipe_model
        self.revision = str(revision or "")
        self.allow_loopback_urls = allow_loopback_urls
        self.resolver = resolver or CameraResolver.from_env()
        self.allow_explicit_sources = bool(allow_explicit_sources)
        self.runtime_url = (runtime_url or os.environ.get("JOSVISION_RUNTIME_URL")
                            or "http://127.0.0.1:8795").rstrip("/")
        self.request_timeout_s = float(request_timeout_s)
        self._lock = threading.RLock()
        self._own_leases: set[str] = set()
        self._lease_channel: dict[str, str] = {}
        self._lease_meta: dict[str, dict] = {}
        self._transport_ports: dict[str, int] = {}
        self._started_at = time.time()

    # -- transporte HTTP loopback -------------------------------------------
    def _call(self, method: str, path: str, body: Optional[dict] = None,
              timeout: Optional[float] = None) -> tuple[int, dict]:
        url = self.runtime_url + path
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.request_timeout_s) as r:
                raw = r.read()
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                return r.status, payload if isinstance(payload, dict) else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                payload = {}
            return exc.code, payload if isinstance(payload, dict) else {}
        except Exception as exc:  # noqa: BLE001
            raise RuntimeUnavailableError(
                f"servicio de runtime no disponible ({url}): {type(exc).__name__}: {exc}")

    @staticmethod
    def _http_error(code: int, payload: dict) -> Exception:
        err = (payload or {}).get("error") or {}
        ec = str(err.get("code") or f"HTTP_{code}")
        msg = str(err.get("message") or ec)
        if code == 503 or ec == "provider_unavailable":
            return ProviderNotAvailableError(f"{ec}: {msg}")
        if code == 400 or ec in ("CONFIG_INVALID", "CAMERA_UNKNOWN"):
            return ValueError(f"{ec}: {msg}")
        if code == 429 or ec == "CAPACITY_EXCEEDED":
            return RuntimeError(f"{ec}: {msg}")
        return RuntimeError(f"{ec}: {msg}")

    # -- disponibilidad y estado --------------------------------------------
    def runtime_available(self) -> tuple[bool, str]:
        try:
            code, data = self._call("GET", "/healthz", timeout=1.5)
        except RuntimeUnavailableError as exc:
            return False, str(exc)
        if code == 200 and data.get("ok"):
            return True, ""
        return False, f"runtime service HTTP {code}"

    def _model_state(self) -> dict:
        path = self.mediapipe_model
        return {"configured": bool(path), "present": bool(path and os.path.isfile(path)),
                "hash_ok": None, "path": path}

    def providers(self) -> list[dict]:
        try:
            code, data = self._call("GET", "/status")
        except RuntimeUnavailableError:
            return []
        return list(data.get("providers") or []) if code == 200 else []

    def provider_real_available(self) -> bool:
        return any(p.get("name") == "mediapipe-pose-server" and p.get("available")
                   for p in self.providers())

    def profiles(self) -> list[dict]:
        try:
            code, data = self._call("GET", "/status")
        except RuntimeUnavailableError:
            return []
        return list(data.get("profiles") or []) if code == 200 else []

    def status(self) -> dict:
        base = {
            "schema": "josvision.labui-realtime/2",
            "enabled": self.enabled,
            "service_active": True,
            "runtime_available": False,
            "runtime_reason": "",
            "provider_real_available": False,
            "model": self._model_state(),
            "ready": False,
            "camera_sources": [],
            "providers": [],
            "profiles": [],
            "sessions": [],
            "leases": [],
            "heartbeat_interval_s": None,
            "ttl_s": None,
        }
        if not self.enabled:
            base["runtime_reason"] = "disabled"
            return base
        try:
            code, data = self._call("GET", "/status")
        except RuntimeUnavailableError as exc:
            base["service_active"] = False
            base["runtime_reason"] = str(exc)
            return base
        if code != 200:
            base["service_active"] = False
            base["runtime_reason"] = f"runtime status HTTP {code}"
            return base
        readiness = data.get("readiness") or {}
        provs = list(data.get("providers") or [])
        real_ok = any(p.get("name") == "mediapipe-pose-server" and p.get("available")
                      for p in provs)
        leases = data.get("leases") or []
        runtimes = {r.get("runtime_id"): r for r in (data.get("runtimes") or [])}
        sessions = []
        for lease in leases:
            rid = lease.get("runtime_id")
            rt = runtimes.get(rid) or {}
            sessions.append({
                "session_id": lease.get("lease_id"),
                "lease_id": lease.get("lease_id"),
                "runtime_id": rid,
                "channel": lease.get("channel"),
                "expires_at_s": lease.get("expires_at_s"),
                "closed": not bool(lease.get("runtime_present", True)),
                "runtime_key": rt.get("runtime_key"),
                "camera": (rt.get("camera") or {}).get("id") if rt else None,
                "source_kind": rt.get("source_kind"),
                "source_real": bool(rt.get("source_real")) if rt else None,
                "provider": rt.get("provider"),
                "profile": rt.get("profile_id"),
            })
        policy = data.get("lease_policy") or {}
        base.update({
            "service_active": True,
            "runtime_available": True,
            "runtime_reason": "",
            "provider_real_available": real_ok,
            "model": {
                "configured": readiness.get("model_configured"),
                "present": readiness.get("model_present"),
                "hash_ok": readiness.get("model_hash_ok"),
                "sha256": readiness.get("model_sha256"),
                "path": self.mediapipe_model,
            },
            "ready": bool(readiness.get("ready")),
            "camera_sources": list(data.get("camera_sources") or []),
            "providers": provs,
            "profiles": list(data.get("profiles") or []),
            "sessions": sessions,
            "leases": leases,
            "heartbeat_interval_s": policy.get("heartbeat_interval_s"),
            "ttl_s": policy.get("ttl_s"),
            "revision": readiness.get("revision"),
        })
        return base

    @staticmethod
    def _validate_local_url(url: str, *, allow_loopback: bool) -> str:
        from urllib.parse import urlsplit
        u = urlsplit(url)
        if u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost", "::1"):
            if not allow_loopback:
                raise ValueError("url loopback no permitida")
            return url
        raise ValueError("solo se admiten URLs locales del laboratorio")

    # -- leases --------------------------------------------------------------
    def _browser_payload(self, payload: dict) -> dict:
        lease_id = str(payload.get("lease_id") or payload.get("session_id") or "")
        runtime_id = payload.get("runtime_id")
        transport = payload.get("transport") or {}
        channel = transport.get("channel") or payload.get("channel")
        with self._lock:
            if lease_id:
                self._own_leases.add(lease_id)
                if channel:
                    self._lease_channel[lease_id] = channel
                self._lease_meta[lease_id] = payload
            port = transport.get("port")
            if channel and isinstance(port, int) and not isinstance(port, bool):
                self._transport_ports[channel] = port
        return {
            "session_id": lease_id,
            "lease_id": lease_id,
            "runtime_id": runtime_id,
            "scope": payload.get("scope"),
            "camera": payload.get("camera"),
            "source_kind": payload.get("source_kind"),
            "source_real": payload.get("source_real"),
            "profile_id": payload.get("profile_id"),
            "profile_version": payload.get("profile_version"),
            "provider": payload.get("provider"),
            "runtime_key": payload.get("runtime_key"),
            "expires_at_s": payload.get("expires_at_s"),
            "heartbeat_interval_s": payload.get("heartbeat_interval_s"),
            "ttl_s": payload.get("ttl_s"),
            "runtime": payload.get("runtime"),
            "source": payload.get("source"),
            "transport": {
                "ws_path": "/rf/lab/ws",
                "channel": channel,
                "lease_id": lease_id,
                "runtime_id": runtime_id,
                "ticket": transport.get("ticket"),
                "mode": "video",
                "protocol": "JVR1",
                "token_window_s": transport.get("token_window_s"),
            },
        }

    def start_session(self, *, camera: dict, source: dict,
                      profile_id: str = "GENERAL_REALTIME",
                      provider_kind: str = "auto") -> dict:
        if not self.enabled:
            raise PermissionError("runtime de laboratorio desactivado (JOSVISION_LABUI_REALTIME=1)")
        camera = camera if isinstance(camera, dict) else {}
        source = source if isinstance(source, dict) else {}
        url = source.get("url")
        if url:
            if not self.allow_explicit_sources:
                raise ValueError("source_url_not_allowed: el cliente no puede dictar la URL")
            self._validate_local_url(str(url), allow_loopback=self.allow_loopback_urls)
        body = {
            "camera": camera,
            "source": source,
            "profile": profile_id,
            "provider": provider_kind,
            "diagnostic": bool(source.get("diagnostic")),
        }
        code, data = self._call("POST", "/v1/leases", body)
        if code != 200 or not data.get("lease_id"):
            if code == 404:
                raise RuntimeError("endpoint de leases no disponible en el runtime")
            raise self._http_error(code, data)
        return self._browser_payload(data)

    def heartbeat(self, session_id: str) -> Optional[dict]:
        sid = urllib.parse.quote(str(session_id), safe="")
        try:
            code, data = self._call("POST", f"/v1/leases/{sid}/heartbeat", {})
        except RuntimeUnavailableError:
            return None
        if code != 200:
            return None
        transport = data.get("transport") or {}
        channel = transport.get("channel")
        port = transport.get("port")
        with self._lock:
            if channel and isinstance(port, int) and not isinstance(port, bool):
                self._transport_ports[channel] = port
        return {
            "session_id": session_id,
            "lease_id": session_id,
            "runtime_id": data.get("runtime_id"),
            "expires_at_s": data.get("expires_at_s"),
            "heartbeat_interval_s": data.get("heartbeat_interval_s"),
            "ttl_s": data.get("ttl_s"),
            "channel": channel,
            "ticket": transport.get("ticket"),
            "ws_path": "/rf/lab/ws",
        }

    def renew_ticket(self, session_id: str) -> Optional[dict]:
        sid = urllib.parse.quote(str(session_id), safe="")
        try:
            code, data = self._call("POST", f"/v1/leases/{sid}/ticket", {})
        except RuntimeUnavailableError:
            return None
        if code != 200:
            return None
        t = data.get("transport") or {}
        channel = t.get("channel") or data.get("channel")
        port = t.get("port")
        with self._lock:
            if channel and isinstance(port, int) and not isinstance(port, bool):
                self._transport_ports[channel] = port
        return {
            "session_id": session_id,
            "lease_id": t.get("lease_id") or session_id,
            "runtime_id": data.get("runtime_id"),
            "channel": channel,
            "ticket": t.get("ticket"),
            "protocol": t.get("protocol") or "JVR1",
            "token_window_s": t.get("token_window_s"),
            "ws_path": "/rf/lab/ws",
        }

    def stop_session(self, session_id: str) -> bool:
        sid = urllib.parse.quote(str(session_id), safe="")
        try:
            code, _data = self._call("DELETE", f"/v1/leases/{sid}")
        except RuntimeUnavailableError:
            return False
        with self._lock:
            self._own_leases.discard(session_id)
            channel = self._lease_channel.pop(session_id, None)
            self._lease_meta.pop(session_id, None)
            if channel:
                self._transport_ports.pop(channel, None)
        return code == 200

    def transport_target(self, channel: str,
                         lease_id: Optional[str] = None) -> Optional[tuple[str, int]]:
        """Destino loopback autorizado para proxiar un canal JVR1 (o None).

        Valida la lease EXACTA (``lease_id`` + ``channel``) contra las leases
        vigentes reportadas por el servicio, no solo el canal. Nunca convierte la
        UI en proxy abierto: host fijo loopback y puerto autorizado por el runtime.
        """
        if not channel:
            return None
        lease_id = str(lease_id or "")
        if not lease_id:
            # El proxy nunca autoriza por canal suelto: exige lease exacta.
            return None
        try:
            code, data = self._call("GET", "/v1/leases", timeout=2.5)
        except RuntimeUnavailableError:
            return None
        if code != 200:
            return None
        port = (data.get("transport") or {}).get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not (0 < port <= 65535):
            return None
        # /v1/leases solo devuelve leases activas (existe y expires_at_s > now).
        active = [(l.get("lease_id"), l.get("channel"))
                  for l in (data.get("leases") or [])]
        if (lease_id, channel) not in active:
            return None
        return ("127.0.0.1", port)

    # -- evidencias / snapshot ----------------------------------------------
    def _record_from_lease(self, data: dict, status: dict) -> dict:
        lease_id = str(data.get("lease_id") or data.get("session_id") or "")
        camera = status.get("camera") or data.get("camera") or {}
        record = {
            "session_id": lease_id,
            "scope": status.get("scope") or data.get("scope"),
            "camera": camera,
            "source_kind": status.get("source_kind") or data.get("source_kind"),
            "source_real": bool(status.get("source_real", data.get("source_real"))),
            "provider": status.get("provider") or data.get("provider") or {},
            "profile": status.get("profile") or {
                "id": data.get("profile_id"), "version": data.get("profile_version")},
            "revision": status.get("revision") or data.get("revision") or self.revision,
            "metrics": status.get("metrics") or {},
            "diagnostics": status.get("diagnostics") or {},
            "coverage_state": status.get("coverage_state"),
            "timing_known": status.get("timing_known"),
            "profile_verdict": status.get("verdict"),
            "presentation": status.get("presentation") or {},
            "counts": status.get("counts") or {},
            "duration_s": status.get("duration_s"),
            "runtime_id": status.get("runtime_id") or data.get("runtime_id"),
            "lease_id": lease_id,
        }
        return record

    def snapshot(self, session_id: str) -> Optional[dict]:
        sid = urllib.parse.quote(str(session_id), safe="")
        try:
            code, data = self._call("GET", f"/v1/leases/{sid}")
        except RuntimeUnavailableError:
            return self.registry.summary(session_id)
        if code != 200:
            return self.registry.summary(session_id)
        status = data.get("status") or {}
        record = self._record_from_lease(data, status)
        saved = self.registry.get(session_id)
        if saved is not None:
            record["physical_latency"] = saved.get(
                "physical_latency", {"status": "SIN MEDIR"})
            if saved.get("created_at"):
                record["created_at"] = saved.get("created_at")
        else:
            record["physical_latency"] = {"status": "SIN MEDIR"}
        if saved is None:
            self.registry.register(record)
        else:
            self.registry.update(session_id, record)
        summary = self.registry.summary(session_id)
        if summary is not None:
            summary["snapshot"] = _public_snapshot(status)
        return summary

    def attach_physical_calibration(self, session_id: str, calibration: dict) -> Optional[dict]:
        if self.registry.get(session_id) is None:
            return None
        return self.registry.set_physical_calibration(session_id, dict(calibration))

    def stop_all(self) -> None:
        """Libera SOLO las leases propias; no cierra motores de otros consumidores."""
        with self._lock:
            ids = list(self._own_leases)
        for sid in ids:
            try:
                self.stop_session(sid)
            except Exception:  # noqa: BLE001
                pass


def _absolute_local(url: str) -> str:
    """Compatibilidad historica: solo URLs relativas del panel público local (Ojos)."""
    if url.startswith("http://") or url.startswith("https://"):
        return url
    path = url
    if path.startswith("/ojos/live"):
        path = path[len("/ojos/live"):]
    elif path.startswith("/rf/live"):
        raise ValueError("la URL de RF no se resuelve contra el rf-live local (aislamiento de instancias)")
    if path.startswith("/latest"):
        path = "/live" + path
    return os.environ.get("JOSVISION_LIVE_BASE", "http://127.0.0.1:8084") + path


def _public_snapshot(status: dict) -> dict:
    """Instantanea publica sin URLs, credenciales ni imagenes."""
    safe = json.loads(json.dumps(status, ensure_ascii=False, default=str))

    def scrub(obj):
        if isinstance(obj, dict):
            return {k: scrub(v) for k, v in obj.items()
                    if k not in ("url", "live_url", "latest_url", "last_error")}
        if isinstance(obj, list):
            return [scrub(v) for v in obj]
        return obj
    return scrub(safe)


__all__ = [
    "RuntimeRegistry", "RuntimeService", "RuntimeUnavailableError",
    "validate_lat01_attempt", "SCHEMA",
    "LAT01_MIN_SAMPLES", "LAT01_MIN_PRESENTED", "LAT01_MIN_DURATION_S",
    "BLOCKING_DIAGNOSTICS", "CameraResolver", "CameraSourceError",
    "ProviderNotAvailableError",
    "make_physical_calibration", "make_screen_loopback_calibration",
    "validate_physical_calibration", "PHYSICAL_CALIBRATION_METHODS",
    "PHYS_MIN_SAMPLES", "TIMING_ONLY_VERDICT_REASONS",
]
