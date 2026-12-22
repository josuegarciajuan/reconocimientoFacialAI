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

PHYSICAL_CALIBRATION_METHODS = ("flash_external_camera", "external_high_speed_camera")


def make_physical_calibration(*, camera: dict, profile: dict, revision: str,
                              p95_ms: float, p99_ms: float, p50_ms: float,
                              samples: int, uncertainty_ms: float,
                              method: str = "flash_external_camera",
                              calibrated_at: Optional[str] = None,
                              operator_reference: str = "") -> dict:
    """Construye (en pruebas/fixtures) una evidencia de calibracion FISICA externa.

    No la invoca el codigo de produccion: un resultado fisico real solo puede
    venir de la medicion externa del usuario. Se incluye un sello de integridad
    sobre los campos para detectar alteraciones.
    """
    body = {
        "schema": "josvision.physical-calibration/1",
        "status": "measured",
        "source": "external_calibration",
        "method": method,
        "camera": {k: str((camera or {}).get(k, "")) for k in ("source", "instance", "id")},
        "profile": {"id": str((profile or {}).get("id", "")),
                    "version": str((profile or {}).get("version", ""))},
        "revision": str(revision or ""),
        "p50_ms": p50_ms, "p95_ms": p95_ms, "p99_ms": p99_ms,
        "samples": samples, "uncertainty_ms": uncertainty_ms,
        "calibrated_at": calibrated_at or _now_iso(),
        "operator_reference": str(operator_reference or ""),
        "browser_confirmation_is_not_physical": True,
    }
    body["integrity"] = {"alg": "sha256", "value": _canonical_sha256(body)}
    return body


def validate_physical_calibration(cal: Optional[dict], *, camera: dict,
                                  profile: dict, expected_revision: str,
                                  now_s: Optional[float] = None) -> dict:
    """Valida una calibracion fisica contra camara, perfil, revision y umbrales.

    Devuelve ``{"ok": bool, "reasons": [...], "p95_ms": float|None}``.
    """
    reasons: list[str] = []
    if not isinstance(cal, dict) or cal.get("status") != "measured":
        return {"ok": False, "reasons": ["physical_latency_not_measured"], "p95_ms": None}
    if cal.get("source") != "external_calibration":
        reasons.append("physical_latency_not_external")
    if cal.get("method") not in PHYSICAL_CALIBRATION_METHODS:
        reasons.append("physical_method_invalid")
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
    # si el perfil declara no satisfecho, no se acepta aunque los numeros parezcan OK
    check("profile_declared", bool(metrics.get("profile_satisfied")),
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
    check("timing_known", bool(record.get("timing_known")), "source_timing_unknown")

    # calibracion fisica externa dentro de umbral (T-COR01-13..T-COR01-19, 23, 28, 29)
    phys = record.get("physical_latency")
    cal = validate_physical_calibration(phys, camera=cam, profile=profile,
                                        expected_revision=str(record.get("revision") or ""))
    checks["physical_latency"] = cal["ok"]
    if not cal["ok"]:
        for r in cal["reasons"]:
            if r not in reasons:
                reasons.append(r)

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

class RuntimeService:
    """Sesiones del motor autonomo dentro del laboratorio (activacion controlada).

    * Las camaras se resuelven en el SERVIDOR por identidad (``CameraResolver``);
      nunca se acepta una URL arbitraria enviada por el navegador.
    * Un proveedor real solicitado y no disponible es un ERROR explicito
      (``ProviderUnavailableError``); jamas se cae en silencio al simulado.
    * Cada sesion publica JVR1 por un ``TransportServer`` interno; la UI expone
      el endpoint WS autenticado con token HMAC por sesion.
    """

    def __init__(self, registry: RuntimeRegistry, *, repo_root: Optional[str] = None,
                 enabled: bool = False, mediapipe_model: Optional[str] = None,
                 revision: str = "", allow_loopback_urls: bool = True,
                 resolver: Optional[CameraResolver] = None,
                 allow_explicit_sources: bool = False,
                 transport_secret: Optional[str] = None,
                 token_window_s: Optional[int] = None,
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
        self._lock = threading.RLock()
        self._engines: dict[str, dict] = {}
        self._transport = None
        self._transport_secret = (transport_secret
                                  if transport_secret is not None
                                  else os.environ.get("JOSVISION_RUNTIME_TOKEN", "")
                                  or uuid.uuid4().hex)
        if token_window_s is None:
            try:
                token_window_s = int(os.environ.get("JOSVISION_WS_TOKEN_WINDOW_S", "300"))
            except ValueError:
                token_window_s = 300
        self._token_window_s = max(30, int(token_window_s))
        if consumers_ttl_s is None:
            try:
                consumers_ttl_s = float(os.environ.get(
                    "JOSVISION_SESSION_CONSUMERS_TTL_S", "15"))
            except ValueError:
                consumers_ttl_s = 15.0
        if startup_ttl_s is None:
            try:
                startup_ttl_s = float(os.environ.get(
                    "JOSVISION_SESSION_STARTUP_TTL_S", "30"))
            except ValueError:
                startup_ttl_s = 30.0
        self._consumers_ttl_s = consumers_ttl_s if consumers_ttl_s and consumers_ttl_s > 0 else None
        self._startup_ttl_s = startup_ttl_s if startup_ttl_s and startup_ttl_s > 0 else None
        from josvision_runtime.camera_runtime import CameraRuntimePool
        self._pool = CameraRuntimePool(
            transport_getter=lambda: self._transport,
            consumers_ttl_s=self._consumers_ttl_s,
            startup_ttl_s=self._startup_ttl_s,
            on_reap=self._on_runtime_reaped)
        self._started_at = time.time()

    # -- disponibilidad ------------------------------------------------------
    def runtime_available(self) -> tuple[bool, str]:
        try:
            import josvision_runtime  # noqa: F401
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, f"josvision_runtime no importable: {type(exc).__name__}"

    def _model_state(self) -> dict:
        path = self.mediapipe_model
        if not path:
            return {"configured": False, "present": False, "hash_ok": False, "path": None}
        present = os.path.isfile(path)
        hash_ok = False
        digest = ""
        if present:
            try:
                from josvision_runtime.inference import POSE_LANDMARKER_LITE_SHA256
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for block in iter(lambda: fh.read(1 << 20), b""):
                        h.update(block)
                digest = h.hexdigest()
                hash_ok = digest == POSE_LANDMARKER_LITE_SHA256
            except Exception:  # noqa: BLE001
                hash_ok = False
        return {"configured": True, "present": present, "hash_ok": hash_ok,
                "sha256": digest or None}

    def providers(self) -> list[dict]:
        ok, _ = self.runtime_available()
        if not ok:
            return []
        from josvision_runtime.inference import provider_catalog
        return provider_catalog(model_path=None, mediapipe_model_path=self.mediapipe_model)

    def provider_real_available(self) -> bool:
        for p in self.providers():
            if p.get("name") == "mediapipe-pose-server":
                return bool(p.get("available"))
        return False

    def profiles(self) -> list[dict]:
        ok, _ = self.runtime_available()
        if not ok:
            return []
        from josvision_runtime.profiles import DEFAULT_PROFILES, profile_summary
        return [profile_summary(p) for p in DEFAULT_PROFILES.values()]

    def _transport_get(self):
        with self._lock:
            if self._transport is None:
                from josvision_runtime.transport import TransportServer
                self._transport = TransportServer(
                    host="127.0.0.1", port=0, secret=self._transport_secret,
                    token_window_s=self._token_window_s).start()
            return self._transport

    @property
    def transport_port(self) -> Optional[int]:
        with self._lock:
            return self._transport.port if self._transport is not None else None

    @property
    def transport_secret(self) -> str:
        return self._transport_secret

    def status(self) -> dict:
        ok, reason = self.runtime_available()
        model = self._model_state()
        with self._lock:
            sessions = [
                {"session_id": sid, "scope": info.get("scope"),
                 "camera": (info.get("camera") or {}).get("id"),
                 "camera_source": (info.get("camera") or {}).get("source"),
                 "source_kind": info.get("source_kind"),
                 "source_real": bool(info.get("source_real")),
                 "provider": (info.get("provider") or {}).get("name"),
                 "provider_real": bool((info.get("provider") or {}).get("is_real")),
                 "profile": info.get("profile_id"), "closed": bool(info.get("closed")),
                 "runtime_key": (info.get("runtime").key
                                 if info.get("runtime") is not None else None)}
                for sid, info in self._engines.items()
            ]
        provs = self.providers() if ok else []
        real_ok = any(p.get("name") == "mediapipe-pose-server" and p.get("available")
                      for p in provs)
        return {
            "schema": "josvision.labui-realtime/1",
            "enabled": self.enabled,
            "service_active": True,
            "runtime_available": ok,
            "runtime_reason": reason,
            "provider_real_available": real_ok,
            "model": model,
            "ready": bool(self.enabled and ok and real_ok and model.get("hash_ok")),
            "camera_sources": self.resolver.sources(),
            "providers": provs,
            "profiles": self.profiles() if ok else [],
            "sessions": sessions,
        }

    @staticmethod
    def _validate_local_url(url: str, *, allow_loopback: bool) -> str:
        from urllib.parse import urlsplit
        u = urlsplit(url)
        if u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost", "::1"):
            if not allow_loopback:
                raise ValueError("url loopback no permitida")
            return url
        raise ValueError("solo se admiten URLs locales del laboratorio")

    # -- creacion de sesiones ------------------------------------------------
    def _on_runtime_reaped(self, runtime) -> None:
        """Un runtime sin consumidores se cerro: se refleja cerrado en la sesion."""
        with self._lock:
            entry = self._engines.get(runtime.session_id)
            if entry is not None:
                entry["closed"] = True
        try:
            self.registry.close(runtime.session_id)
        except Exception:  # noqa: BLE001
            pass

    def _entry_from_runtime(self, runtime) -> dict:
        return {
            "engine": runtime.engine, "source": runtime.source,
            "transport": runtime.transport, "runtime": runtime,
            "revision": runtime.revision,
            "session_id": runtime.session_id, "scope": runtime.scope,
            "instance": runtime.instance, "camera": dict(runtime.camera),
            "source_kind": runtime.source_kind, "source_real": runtime.source_real,
            "provider": runtime.provider_info, "profile_id": runtime.profile_id,
            "profile_version": runtime.profile_version, "closed": False,
            "clock_domain": runtime.clock.domain,
            "channel": runtime.channel, "started_at_s": runtime.started_at_s,
        }

    def _session_payload(self, runtime) -> dict:
        from josvision_runtime.transport import make_token
        client_ticket = make_token(self._transport_secret, runtime.channel, time.time(),
                                   window_s=self._token_window_s)
        return {
            "session_id": runtime.session_id,
            "scope": runtime.scope,
            "source_kind": runtime.source_kind,
            "source_real": runtime.source_real,
            "profile_id": runtime.profile_id,
            "provider": runtime.provider_info,
            "transport": {"ws_path": "/rf/lab/ws", "channel": runtime.channel,
                          "ticket": client_ticket, "mode": "video",
                          "protocol": "JVR1", "token_window_s": self._token_window_s},
        }

    def renew_ticket(self, session_id: str) -> Optional[dict]:
        """Emite un ticket HMAC nuevo para una sesion activa (reconexion WS)."""
        with self._lock:
            entry = self._engines.get(str(session_id))
        runtime = entry.get("runtime") if entry is not None else None
        if runtime is None or runtime.closed or entry.get("closed"):
            return None
        from josvision_runtime.transport import make_token
        ticket = make_token(self._transport_secret, runtime.channel, time.time(),
                            window_s=self._token_window_s)
        return {"session_id": runtime.session_id, "channel": runtime.channel,
                "ticket": ticket, "protocol": "JVR1",
                "token_window_s": self._token_window_s}

    def start_session(self, *, camera: dict, source: dict, profile_id: str = "GENERAL_REALTIME",
                      provider_kind: str = "auto") -> dict:
        """Inicia una sesion real del motor.

        ``camera``: identidad {source, instance, id, name}. El servidor resuelve
        la fuente. ``source`` solo se admite para pruebas internas explícitas
        (``allow_explicit_sources=True``) o para fuentes sinteticas del banco.

        El motor (fuente + planificador + modelo) se COMPARTE por la clave
        generica ``(scope, instance, camera_id, source_kind, provider, profile)``:
        pedir de nuevo la misma camara con el mismo perfil/proveedor reutiliza el
        runtime existente en vez de abrir otra captura o cargar otro modelo.
        """
        if not self.enabled:
            raise PermissionError("runtime de laboratorio desactivado (JOSVISION_LABUI_REALTIME=1)")
        ok, reason = self.runtime_available()
        if not ok:
            raise RuntimeError(reason)
        from josvision_runtime import (
            SimulatedPoseProvider, build_provider, get_profile, open_source,
        )
        from josvision_runtime.camera_runtime import (
            CameraRuntime, canonical_provider_name, make_runtime_key,
        )
        from josvision_runtime.sources import LocalClock

        source = source if isinstance(source, dict) else {}
        camera = camera if isinstance(camera, dict) else {}
        kind = str(source.get("kind") or "")
        scope = str(camera.get("source") or "lab")
        instance = str(camera.get("instance") or scope)
        camera_id = str(camera.get("id") or "")
        if not camera_id:
            raise ValueError("camara sin id")
        profile = get_profile(profile_id)

        # 1) Resolver la fuente (sin abrir conexion) para conocer su tipo.
        synthetic = kind == "synthetic" and source.get("diagnostic") is True
        resolved: Optional[dict] = None
        url = None
        if synthetic:
            source_kind = "synthetic"
            source_real = False
        else:
            explicit = bool(source.get("url"))
            if explicit:
                if not self.allow_explicit_sources:
                    raise ValueError("source_url_not_allowed: el cliente no puede dictar la URL")
                url = self._validate_local_url(str(source.get("url")),
                                               allow_loopback=self.allow_loopback_urls)
                resolved_kind = kind or "mjpeg_http"
                if resolved_kind not in ("mjpeg_http", "snapshot"):
                    raise ValueError(f"tipo de fuente no admitido: {resolved_kind!r}")
                resolved = {"kind": resolved_kind, "url": url, "source": scope,
                            "instance": instance, "camera_id": camera_id}
            else:
                try:
                    resolved = self.resolver.resolve(camera)
                except CameraSourceError as exc:
                    raise ValueError(f"{exc.code}: {exc.message}") from exc
            source_kind = resolved["kind"]
            instance = str(resolved.get("instance") or instance)
            if source_kind not in ("mjpeg_http", "snapshot"):
                raise ValueError(f"tipo de fuente no admitido en el laboratorio: {source_kind!r}")
            source_real = True

        # 2) Clave generica de runtime compartido (sin cargar el modelo aun).
        provider_name = canonical_provider_name(provider_kind)
        runtime_key = make_runtime_key(
            scope=scope, instance=instance, camera_id=camera_id,
            source_kind=source_kind, provider=provider_name, profile=profile["id"])
        existing = self._pool.get_by_key(runtime_key)
        if existing is not None and not existing.closed:
            if camera.get("name"):
                existing.camera["name"] = camera.get("name")
            return self._session_payload(existing)

        # 3) Construir proveedor y fuente solo si no habia runtime compartido.
        provider, provider_info = self._build_provider(
            provider_kind, SimulatedPoseProvider, build_provider,
            model_path=self.mediapipe_model, unavailable_cls=ProviderNotAvailableError)
        session_id = "rts-" + uuid.uuid4().hex[:12]
        clock = LocalClock()
        if synthetic:
            src = open_source("synthetic", scope=scope, camera_id=camera_id,
                              session_id=session_id,
                              fps=float(source.get("fps") or 30), width=320, height=240,
                              origin="known", clock=clock)
        elif source_kind == "mjpeg_http":
            src = open_source("mjpeg_http", scope=scope, camera_id=camera_id,
                              session_id=session_id, url=resolved["url"], clock=clock)
        else:  # snapshot
            src = open_source("snapshot", scope=scope, camera_id=camera_id,
                              session_id=session_id, url=resolved["url"], clock=clock,
                              interval_s=float(source.get("interval_s") or 0.2))

        transport = self._transport_get()
        runtime = CameraRuntime.create(
            key=runtime_key, scope=scope, instance=instance, camera_id=camera_id,
            camera=dict(camera), source_kind=source_kind, source_real=source_real,
            source=src, provider=provider, clock=clock, profile=profile,
            provider_info=provider_info, revision=self.revision, transport=transport,
            session_id=session_id,
            consumers_ttl_s=self._consumers_ttl_s,
            startup_ttl_s=self._startup_ttl_s)
        runtime.start()
        self._pool.register(runtime)
        self._pool.start_reaper()
        entry = self._entry_from_runtime(runtime)
        with self._lock:
            self._engines[session_id] = entry
        self._publish_snapshot(session_id)
        return self._session_payload(runtime)

    @staticmethod
    def _build_provider(provider_kind: str, simulated_cls, build_provider, *,
                        model_path: Optional[str] = None, unavailable_cls=None):
        """Elige proveedor. Un proveedor real pedido y no disponible es ERROR.

        El simulado SOLO se usa si se pide explicitamente (diagnostico/banco).
        """
        kind = str(provider_kind or "auto").strip().lower()
        if kind in ("simulated", "simulated-pose"):
            prov = simulated_cls()
            return prov, prov.info().as_dict()
        real_kind = {"auto": "mediapipe", "real": "mediapipe", "mediapipe": "mediapipe",
                     "onnx": "onnx", "rtmpose": "onnx"}.get(kind)
        if real_kind is None:
            raise ValueError(f"proveedor desconocido: {provider_kind!r}")
        prov = build_provider(real_kind, model_path=model_path)
        info = prov.info()
        if not info.available:
            try:
                prov.close()
            except Exception:  # noqa: BLE001
                pass
            exc_cls = unavailable_cls or RuntimeError
            raise exc_cls(f"{info.name}: {info.unavailable_reason or 'no disponible'}")
        return prov, info.as_dict()

    def _presentation_stats(self, entry: dict) -> dict:
        transport = entry.get("transport")
        channel = entry.get("channel")
        reports: list[dict] = []
        if transport is not None and channel:
            reports = transport.presentation_reports(channel)
        valid = []
        seen = set()
        for r in reports:
            seq = r.get("seq")
            fid = r.get("frame_id")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
                continue
            if not isinstance(fid, str) or not fid:
                continue
            key = (seq, fid)
            if key in seen:
                continue
            seen.add(key)
            t = _num(r.get("_received_s"))
            if t is None:
                continue
            valid.append((t, seq, fid))
        valid.sort()
        visual_fps = None
        if len(valid) >= 2:
            span = valid[-1][0] - valid[0][0]
            if span > 0.05:
                visual_fps = round((len(valid) - 1) / span, 3)
        # tasa visual reciente (ultimos 2 s) para detectar estancamiento
        recent = [v for v in valid if valid and v[0] >= valid[-1][0] - 2.0] if valid else []
        recent_fps = None
        if len(recent) >= 2 and recent[-1][0] - recent[0][0] > 0.05:
            recent_fps = round((len(recent) - 1) / (recent[-1][0] - recent[0][0]), 3)
        last = valid[-1] if valid else None
        return {
            "source": "browser_confirmation",
            "physical": False,
            "note": "confirmacion del consumidor; no es prueba fisica de encendido de pixeles",
            "reports": len(reports),
            "frames_presented": len(valid),
            "unique_frames": len(seen),
            "visual_fps": recent_fps if recent_fps is not None else visual_fps,
            "visual_fps_overall": visual_fps,
            "last_presented_seq": last[1] if last else None,
            "last_presented_frame_id": last[2] if last else None,
            "age_s": (round(time.time() - last[0], 3) if last else None),
        }

    def _distributed_frames(self, entry: dict) -> int:
        transport = entry.get("transport")
        channel = entry.get("channel")
        if transport is None or not channel:
            return 0
        try:
            stats = transport.channel_stats(channel)
        except Exception:  # noqa: BLE001
            return 0
        return int(sum(int(s.get("video_sent") or 0) for s in stats.get("subscribers") or []))

    def _publish_snapshot(self, session_id: str) -> Optional[dict]:
        with self._lock:
            entry = self._engines.get(session_id)
        if entry is None:
            return None
        engine = entry["engine"]
        st = engine.status()
        proc = st.get("processing") or {}
        latency = st.get("latency") or {}
        internal = latency.get("internal") or {}
        counters = proc.get("counters") or {}
        presentation = self._presentation_stats(entry)
        distributed = self._distributed_frames(entry)
        duration_s = max(0.0, time.time() - float(entry.get("started_at_s") or time.time()))
        metrics = {
            "samples": internal.get("n"),
            "p50_ms": internal.get("p50"), "p95_ms": internal.get("p95"),
            "p99_ms": internal.get("p99"), "max_ms": internal.get("max"),
            "input_fps": proc.get("input_fps"),
            "analyzed_fps": proc.get("perception_fps"),
            "visual_fps": presentation.get("visual_fps"),
            "quality": (st.get("metrics") or {}).get("quality"),
            "max_age_ms": (st.get("metrics") or {}).get("max_age_ms"),
            "max_gap_ms": (st.get("metrics") or {}).get("max_gap_ms"),
            "identity_mismatches": (st.get("synchronization") or {}).get("mismatches"),
            "expired_used": int((st.get("synchronization") or {}).get("expired") or 0),
            "profile_satisfied": bool((st.get("verdict") or {}).get("satisfied")),
            "duration_s": round(duration_s, 2),
            "presented_frames": presentation.get("frames_presented"),
            "distributed_frames": distributed,
        }
        diag = st.get("diagnostics") or {}
        source_state = ((st.get("source") or {}).get("state"))
        record = {
            "session_id": session_id, "scope": entry["scope"], "camera": entry["camera"],
            "source_kind": entry["source_kind"], "source_real": entry["source_real"],
            "provider": proc.get("provider") or entry.get("provider") or {},
            "profile": st.get("profile") or {"id": entry.get("profile_id"),
                                             "version": entry.get("profile_version")},
            "revision": entry.get("revision") or (st.get("engine") or {}).get("revision"),
            "metrics": metrics, "diagnostics": {
                "confirmed": diag.get("confirmed") or [], "suspected": diag.get("suspected") or []},
            "coverage_state": (st.get("coverage") or {}).get("state"),
            "physical_latency": (self.registry.get(session_id) or {}).get(
                "physical_latency", {"status": "SIN MEDIR"}),
            "timing_known": (st.get("source") or {}).get("timing_known"),
            "presentation": presentation,
            "counts": {"frames_published": counters.get("frames_published"),
                       "frames_distributed": distributed,
                       "frames_presented": presentation.get("frames_presented"),
                       "frames_expired": counters.get("frames_expired"),
                       "frames_dropped": counters.get("frames_dropped"),
                       "frames_replaced": counters.get("frames_replaced"),
                       "frames_mismatch": counters.get("frames_mismatch")},
            "source_state": source_state,
            "source_connected": source_state in ("streaming", "connected", "running"),
            "duration_s": round(duration_s, 2),
        }
        saved = self.registry.get(session_id)
        if saved is not None:
            self.registry.update(session_id, record)
        else:
            self.registry.register(record)
        return record

    def snapshot(self, session_id: str) -> Optional[dict]:
        with self._lock:
            entry = self._engines.get(session_id)
        if entry is None:
            return self.registry.summary(session_id)
        if entry.get("closed"):
            return self.registry.summary(session_id)
        self._publish_snapshot(session_id)
        summary = self.registry.summary(session_id)
        with self._lock:
            engine = entry["engine"]
        if summary is not None and engine is not None:
            summary["snapshot"] = _public_snapshot(engine.status())
        return summary

    def attach_physical_calibration(self, session_id: str, calibration: dict) -> Optional[dict]:
        """Asocia una calibracion fisica EXTERNA a una sesion (validable despues)."""
        with self._lock:
            entry = self._engines.get(session_id)
        if entry is None:
            return None
        return self.registry.set_physical_calibration(session_id, dict(calibration))

    def stop_session(self, session_id: str) -> bool:
        with self._lock:
            entry = self._engines.get(session_id)
            if entry is None:
                return False
            entry["closed"] = True
            runtime = entry.get("runtime")
            engine = entry.get("engine")
        try:
            self._publish_snapshot(session_id)
        except Exception:  # noqa: BLE001
            pass
        if runtime is not None:
            runtime.close()
            self._pool.remove(session_id)
        elif engine is not None:
            try:
                engine.close()
            except Exception:  # noqa: BLE001
                pass
        self.registry.close(session_id)
        return True

    def stop_all(self) -> None:
        try:
            self._pool.stop()
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            ids = list(self._engines)
        for sid in ids:
            self.stop_session(sid)
        with self._lock:
            transport = self._transport
            self._transport = None
        if transport is not None:
            try:
                transport.stop()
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
    "RuntimeRegistry", "RuntimeService", "validate_lat01_attempt", "SCHEMA",
    "LAT01_MIN_SAMPLES", "LAT01_MIN_PRESENTED", "LAT01_MIN_DURATION_S",
    "BLOCKING_DIAGNOSTICS", "CameraResolver", "CameraSourceError",
    "ProviderNotAvailableError",
    "make_physical_calibration", "validate_physical_calibration",
    "PHYS_MIN_SAMPLES",
]
