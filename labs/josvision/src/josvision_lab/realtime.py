"""Servicio de runtime en el laboratorio y validacion autoritativa de LAT-01.

Dos piezas:

* ``RuntimeRegistry`` - registro de sesiones de percepcion creadas por el
  SERVIDOR (nunca por el navegador). Guarda la instantanea autoritativa de
  metricas y diagnostico de cada sesion.
* ``RuntimeService``  - crea/detiene sesiones del motor ``josvision_runtime``
  (import perezoso: si el paquete no esta instalado, se declara no disponible).
* ``validate_lat01_attempt`` - reglas de aprobacion de LAT-01 validadas en
  servidor: fuente real, evidencia suficiente, revision vigente, sin
  incumplimientos bloqueantes y latencia fisica medida. Las metricas que el
  cliente declare NO se usan: se leen del registro del servidor.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

SCHEMA = "josvision.realtime-registry/1"

LAT01_MIN_SAMPLES = 20
LAT01_MIN_P95_MS = None          # el perfil decide; aqui solo se exige que exista
BLOCKING_DIAGNOSTICS = {
    "SOURCE_FPS_TOO_LOW", "SOURCE_STALLED", "INFERENCE_TOO_SLOW", "INFERENCE_OVERLOAD",
    "TRANSPORT_TOO_SLOW", "RENDER_TOO_SLOW", "FRAME_RESULT_MISMATCH",
    "LATENCY_ACCUMULATING", "LATENCY_TOO_HIGH", "TEMPORAL_COVERAGE_INSUFFICIENT",
    "PROFILE_NOT_SATISFIED", "DECODER_TOO_SLOW",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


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
                # conserva las 128 mas recientes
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

    def summary(self, session_id: str) -> Optional[dict]:
        """Resumen sin secretos ni URLs para validar intentos y exportar."""
        rec = self.get(session_id)
        if rec is None:
            return None
        cam = rec.get("camera") or {}
        return {
            "session_id": rec["session_id"],
            "scope": rec.get("scope"),
            "camera": {k: cam.get(k) for k in ("source", "instance", "id", "name")} if cam else None,
            "source_kind": rec.get("source_kind"),
            "source_real": bool(rec.get("source_real")),
            "provider": rec.get("provider") or {},
            "profile": rec.get("profile") or {},
            "revision": rec.get("revision"),
            "metrics": rec.get("metrics") or {},
            "diagnostics": rec.get("diagnostics") or {},
            "coverage_state": rec.get("coverage_state"),
            "physical_latency": rec.get("physical_latency") or {"status": "SIN MEDIR"},
            "timing_known": rec.get("timing_known"),
            "created_at": rec.get("created_at"),
            "closed": bool(rec.get("closed")),
        }


def validate_lat01_attempt(record: Optional[dict], *, expected_revision: str,
                           camera_ref: Optional[dict]) -> dict:
    """Reglas de elegibilidad de LAT-01 (servidor). Devuelve ``{eligible, reasons, checks}``."""
    reasons: list[str] = []
    checks: dict = {}
    if record is None:
        return {"eligible": False, "reasons": ["runtime_session_missing"],
                "checks": {"session": False}}

    def check(name: str, ok: bool, reason: str) -> None:
        checks[name] = bool(ok)
        if not ok:
            reasons.append(reason)

    check("revision", (not expected_revision) or (record.get("revision") == expected_revision),
          "session_revision_mismatch")
    cam = record.get("camera") or {}
    if camera_ref:
        same_camera = all(str(cam.get(k, "")) == str(camera_ref.get(k, ""))
                          for k in ("source", "instance", "id")) and bool(cam.get("id"))
        check("camera", same_camera, "session_camera_mismatch")
    else:
        check("camera", False, "session_camera_mismatch")
    source_kind = str(record.get("source_kind") or "")
    check("source_real", bool(record.get("source_real")) and source_kind not in ("synthetic", ""),
          "session_synthetic")
    provider = record.get("provider") or {}
    check("provider_real", bool(provider.get("is_real")), "provider_not_real")
    metrics = record.get("metrics") or {}
    samples = metrics.get("samples")
    have_metrics = (
        isinstance(samples, (int, float)) and not isinstance(samples, bool)
        and samples >= LAT01_MIN_SAMPLES
        and metrics.get("p95_ms") is not None and metrics.get("p50_ms") is not None
        and metrics.get("analyzed_fps") is not None
        and metrics.get("input_fps") is not None)
    check("evidence_sufficient", have_metrics, "evidence_insufficient")
    check("evidence_valid",
          not metrics.get("identity_mismatches") and not metrics.get("expired_used"),
          "evidence_invalid")
    diag = record.get("diagnostics") or {}
    confirmed = set(diag.get("confirmed") or [])
    blocking = sorted(confirmed & BLOCKING_DIAGNOSTICS)
    checks["diagnostics"] = not blocking
    if blocking:
        reasons.append("diagnostics_blocking")
    check("coverage", record.get("coverage_state") == "OK", "coverage_not_ok")
    check("timing_known", bool(record.get("timing_known")), "source_timing_unknown")
    profile = record.get("profile") or {}
    check("profile_satisfied", bool(metrics.get("profile_satisfied")), "profile_not_satisfied")
    phys = record.get("physical_latency") or {}
    check("physical_latency", phys.get("status") == "measured"
          and phys.get("p95_ms") is not None, "physical_latency_not_measured")
    return {
        "eligible": not reasons,
        "reasons": reasons,
        "checks": checks,
        "blocking_diagnostics": blocking,
        "profile_version": profile.get("version"),
    }


class RuntimeService:
    """Sesiones del motor autonomo dentro del laboratorio (activacion controlada).

    * Solo escucha/consume destinos locales permitidos (rutas relativas del
      panel o loopback); nunca devuelve URLs ni credenciales.
    * Los proveedores reales se usan solo si estan disponibles; si no, la sesion
      corre con el proveedor simulado MARCADO como no real.
    """

    def __init__(self, registry: RuntimeRegistry, *, repo_root: Optional[str] = None,
                 enabled: bool = False, mediapipe_model: Optional[str] = None,
                 revision: str = "", allow_loopback_urls: bool = True):
        self.registry = registry
        self.repo_root = repo_root
        self.enabled = bool(enabled)
        self.mediapipe_model = mediapipe_model
        self.revision = str(revision or "")
        self.allow_loopback_urls = allow_loopback_urls
        self._lock = threading.RLock()
        self._engines: dict[str, dict] = {}

    # -- disponibilidad ------------------------------------------------------
    def runtime_available(self) -> tuple[bool, str]:
        try:
            import josvision_runtime  # noqa: F401
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, f"josvision_runtime no importable: {type(exc).__name__}"

    def providers(self) -> list[dict]:
        ok, _ = self.runtime_available()
        if not ok:
            return []
        from josvision_runtime.inference import provider_catalog
        return provider_catalog(model_path=None, mediapipe_model_path=self.mediapipe_model)

    def profiles(self) -> list[dict]:
        ok, _ = self.runtime_available()
        if not ok:
            return []
        from josvision_runtime.profiles import DEFAULT_PROFILES, profile_summary
        return [profile_summary(p) for p in DEFAULT_PROFILES.values()]

    def status(self) -> dict:
        ok, reason = self.runtime_available()
        with self._lock:
            sessions = [
                {"session_id": sid, "scope": info.get("scope"),
                 "camera": (info.get("camera") or {}).get("id"),
                 "source_kind": info.get("source_kind"),
                 "source_real": bool(info.get("source_real")),
                 "profile": info.get("profile_id"), "closed": bool(info.get("closed"))}
                for sid, info in self._engines.items()
            ]
        return {
            "schema": "josvision.labui-realtime/1",
            "enabled": self.enabled,
            "runtime_available": ok,
            "runtime_reason": reason,
            "providers": self.providers() if ok else [],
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
    def start_session(self, *, camera: dict, source: dict, profile_id: str = "GENERAL_REALTIME",
                      provider_kind: str = "auto") -> dict:
        """Inicia una sesion real del motor. ``source``: {kind, url?}."""
        if not self.enabled:
            raise PermissionError("runtime de laboratorio desactivado (JOSVISION_LABUI_REALTIME=1)")
        ok, reason = self.runtime_available()
        if not ok:
            raise RuntimeError(reason)
        from josvision_runtime import (
            EngineConfig, RealtimeEngine, SimulatedPoseProvider, build_provider, get_profile,
            open_source,
        )
        from josvision_runtime.sources import LocalClock

        kind = str((source or {}).get("kind") or "")
        if kind not in ("mjpeg_http", "snapshot", "synthetic"):
            raise ValueError(f"tipo de fuente no admitido en el laboratorio: {kind!r}")
        scope = str(camera.get("source") or "lab")
        camera_id = str(camera.get("id") or "")
        if not camera_id:
            raise ValueError("camara sin id")
        session_id = "rts-" + uuid.uuid4().hex[:12]
        clock = LocalClock()

        if kind == "synthetic":
            src = open_source("synthetic", scope=scope, camera_id=camera_id, session_id=session_id,
                              fps=float(source.get("fps") or 30), width=320, height=240,
                              origin="known", clock=clock)
            source_real = False
        else:
            url = str(source.get("url") or "")
            url = self._validate_local_url(url, allow_loopback=self.allow_loopback_urls)
            if kind == "mjpeg_http":
                src = open_source("mjpeg_http", scope=scope, camera_id=camera_id,
                                  session_id=session_id, url=_absolute_local(url), clock=clock)
            else:
                src = open_source("snapshot", scope=scope, camera_id=camera_id,
                                  session_id=session_id, url=_absolute_local(url), clock=clock,
                                  interval_s=float(source.get("interval_s") or 0.2))
            source_real = True

        provider, provider_info = self._build_provider(provider_kind, SimulatedPoseProvider,
                                                        build_provider,
                                                        model_path=self.mediapipe_model)
        profile = get_profile(profile_id)
        config = EngineConfig(scope=scope, session_id=session_id, profile=profile,
                              channel=f"{scope}:{camera_id}", workers=1,
                              revision=self.revision)
        engine = RealtimeEngine(src, provider, config=config, clock=clock)
        engine.start()
        info = {
            "session_id": session_id, "scope": scope, "camera": dict(camera),
            "source_kind": kind, "source_real": source_real,
            "provider": provider_info, "profile_id": profile["id"],
            "profile_version": profile["version"], "closed": False,
            "clock_domain": clock.domain, "revision": self.revision,
        }
        with self._lock:
            self._engines[session_id] = {"engine": engine, "source": src, **info}
        self._publish_snapshot(session_id)
        return {"session_id": session_id, **{k: info[k] for k in
                ("scope", "source_kind", "source_real", "profile_id", "provider")}}

    @staticmethod
    def _build_provider(provider_kind: str, simulated_cls, build_provider, *,
                        model_path: Optional[str] = None):
        """Elige proveedor. Nunca presenta el simulado como real."""
        if provider_kind in ("auto", "mediapipe") and model_path:
            try:
                prov = build_provider("mediapipe", model_path=model_path)
                info = prov.info()
                if info.available:
                    return prov, info.as_dict()
            except Exception:  # noqa: BLE001
                pass
        prov = simulated_cls()
        return prov, prov.info().as_dict()

    def _publish_snapshot(self, session_id: str) -> Optional[dict]:
        with self._lock:
            entry = self._engines.get(session_id)
        if entry is None:
            return None
        engine = entry["engine"]
        st = engine.status()
        proc = st.get("processing") or {}
        sched_cam = next(iter((proc.get("scheduler") or {}).get("cameras", {}).values()), {})
        latency = st.get("latency") or {}
        internal = latency.get("internal") or {}
        result_age = latency.get("result_age") or {}
        metrics = {
            "samples": internal.get("n"),
            "p50_ms": internal.get("p50"), "p95_ms": internal.get("p95"),
            "p99_ms": internal.get("p99"), "max_ms": internal.get("max"),
            "input_fps": proc.get("input_fps"),
            "analyzed_fps": proc.get("perception_fps"),
            "visual_fps": None,
            "quality": (st.get("metrics") or {}).get("quality"),
            "max_age_ms": (st.get("metrics") or {}).get("max_age_ms"),
            "max_gap_ms": (st.get("metrics") or {}).get("max_gap_ms"),
            "identity_mismatches": (st.get("synchronization") or {}).get("mismatches"),
            "expired_used": 0,
            "profile_satisfied": bool((st.get("verdict") or {}).get("satisfied")),
        }
        diag = st.get("diagnostics") or {}
        record = {
            "session_id": session_id, "scope": entry["scope"], "camera": entry["camera"],
            "source_kind": entry["source_kind"], "source_real": entry["source_real"],
            "provider": proc.get("provider") or {}, "profile": st.get("profile") or {},
            "revision": entry.get("revision") or (st.get("engine") or {}).get("revision"),
            "metrics": metrics, "diagnostics": {
                "confirmed": diag.get("confirmed") or [], "suspected": diag.get("suspected") or []},
            "coverage_state": (st.get("coverage") or {}).get("state"),
            "physical_latency": {"status": "SIN MEDIR"},
            "timing_known": (st.get("source") or {}).get("timing_known"),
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

    def stop_session(self, session_id: str) -> bool:
        with self._lock:
            entry = self._engines.get(session_id)
            if entry is None:
                return False
            entry["closed"] = True
            engine = entry.get("engine")
        try:
            self._publish_snapshot(session_id)
        except Exception:  # noqa: BLE001
            pass
        if engine is not None:
            try:
                engine.close()
            except Exception:  # noqa: BLE001
                pass
        self.registry.close(session_id)
        return True

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._engines)
        for sid in ids:
            self.stop_session(sid)


def _absolute_local(url: str) -> str:
    """Las URLs relativas del panel se resuelven al rf-live local (127.0.0.1:8084)."""
    if url.startswith("http://") or url.startswith("https://"):
        return url
    path = url
    for prefix in ("/rf/live", "/ojos/live"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    # /rf/live?id=3&token=.. -> /live?id=3&token=.. en rf-live local
    if path.startswith("/latest"):
        path = "/live" + path
    return "http://127.0.0.1:8084" + path


def _public_snapshot(status: dict) -> dict:
    """Instantanea publica sin URLs, credenciales ni imagenes."""
    import json
    safe = json.loads(json.dumps(status, ensure_ascii=False, default=str))
    # elimina claves que puedan contener secretos/URLs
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
    "LAT01_MIN_SAMPLES", "BLOCKING_DIAGNOSTICS",
]
