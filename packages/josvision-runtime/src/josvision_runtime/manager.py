"""Gestor de runtimes y leases del servicio autonomo ``rf-josvision-runtime``.

Un unico proceso atiende VARIAS sesiones de camara creadas dinamicamente (no
una camara fija por proceso). Arranca SIN abrir camaras: solo crea runtimes
cuando se piden por la API loopback.

Modelo:

* **Runtime** (``CameraRuntime``): un motor por clave generica
  ``(scope, instance, camera_id, source_kind, provider, profile)``. Es el unico
  propietario de la fuente, la captura, el planificador, el proveedor/engine y
  el transporte JVR1.
* **Lease**: cada consumidor recibe su propia lease sobre un runtime
  compartido. ``runtime_id`` identifica el motor y ``lease_id`` al consumidor.
  Cerrar/expirar una lease no afecta a las demas; el runtime se cierra cuando
  desaparece su ultima lease.

API loopback (solo 127.0.0.1):
  GET  /healthz                          servicio vivo
  GET  /readyz                           listo para aceptar sesiones con proveedor real
  GET  /status                           estados + runtimes + leases (sin URLs/secretos)
  POST /v1/leases                        crear lease (adquisicion atomica)
  GET  /v1/leases                        leases activas + puerto de transporte
  GET  /v1/leases/<lease_id>             lease + estado/metricas del runtime
  POST /v1/leases/<lease_id>/heartbeat   renovar lease y ticket
  POST /v1/leases/<lease_id>/ticket      emitir ticket HMAC nuevo
  DELETE /v1/leases/<lease_id>           liberar lease (idempotente)
  GET  /v1/runtimes/<runtime_id>         estado/metricas del runtime

Adaptadores de compatibilidad (mapean explicitamente a leases):
  POST   /sessions             -> POST   /v1/leases
  GET    /sessions/<id>        -> GET    /v1/leases/<id>
  DELETE /sessions/<id>        -> DELETE /v1/leases/<id>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from .camera_runtime import (
    CameraRuntime, CameraRuntimePool, canonical_provider_name, make_runtime_key,
)
from .cameras import CameraResolver, CameraSourceError
from .inference import (
    POSE_LANDMARKER_LITE_SHA256, ProviderUnavailableError, SimulatedPoseProvider,
    build_provider, provider_catalog,
)
from .leases import (
    DEFAULT_GRACE_S, DEFAULT_HEARTBEAT_INTERVAL_S, DEFAULT_LEASE_TTL_S, LeaseManager,
)
from .profiles import DEFAULT_PROFILES, get_profile, profile_summary
from .revision import RuntimeMarker, write_marker
from .sources import SOURCE_FACTORIES, LocalClock, SourceError, open_source
from .transport import TransportServer, make_token


class ProviderRequiredError(RuntimeError):
    code = "provider_unavailable"


def model_state(path: Optional[str]) -> dict:
    if not path:
        return {"configured": False, "present": False, "hash_ok": False, "sha256": None}
    present = os.path.isfile(path)
    digest = None
    hash_ok = False
    if present:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
        digest = h.hexdigest()
        hash_ok = digest == POSE_LANDMARKER_LITE_SHA256
    return {"configured": True, "present": present, "hash_ok": hash_ok, "sha256": digest}


class SessionManager:
    def __init__(self, *, model_path: Optional[str], revision: str = "",
                 transport_secret: Optional[str] = None,
                 resolver: Optional[CameraResolver] = None,
                 revision_marker: Optional[dict] = None,
                 lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
                 lease_heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
                 lease_grace_s: float = DEFAULT_GRACE_S,
                 lease_sweep_interval_s: float = 0.5,
                 clock_s: Optional[Callable[[], float]] = None,
                 start_reaper: bool = True):
        self.model_path = model_path
        self.revision_marker = revision_marker or {}
        # La revision anunciada es la CARGADA al arrancar (capturada una vez), no
        # una lectura dinamica de Git por peticion.
        self.revision = str(revision or self.revision_marker.get("revision") or "")
        self.resolver = resolver or CameraResolver.from_env()
        shared_key = transport_secret if transport_secret is not None else (
            os.environ.get("JOSVISION_RUNTIME_TOKEN", "") or uuid.uuid4().hex)
        self._signing_key = shared_key
        self._token_window_s = 300
        self._clock_s = clock_s or time.time
        self.transport = TransportServer(host="127.0.0.1", port=0, secret=shared_key,
                                         token_window_s=self._token_window_s,
                                         health_provider=self.readiness,
                                         time_s=self._clock_s)
        self.transport.start()
        self._lock = threading.RLock()
        self._started_at = self._clock_s()
        # Un unico motor por clave generica, compartido por leases.
        self._pool = CameraRuntimePool()
        self._leases = LeaseManager(
            pool=self._pool,
            ttl_s=lease_ttl_s,
            heartbeat_interval_s=lease_heartbeat_interval_s,
            grace_s=lease_grace_s,
            clock_s=self._clock_s,
            on_revoke=self._revoke_transport_lease,
            sweep_interval_s=lease_sweep_interval_s,
        )
        # El transporte valida la vigencia EXACTA de la lease en cada handshake y
        # durante toda la conexion (sin depender de que pase el reaper).
        self.transport.set_lease_validator(self._lease_transport_valid)
        if start_reaper:
            self._leases.start_reaper()

    # -- autorizacion de transporte por lease --------------------------------
    def _revoke_transport_lease(self, lease) -> None:
        try:
            self.transport.revoke_lease(lease.lease_id)
        except Exception:  # noqa: BLE001
            pass

    def _lease_transport_valid(self, channel: str, lease_id: str,
                               runtime_id: str = "") -> bool:
        if not lease_id:
            return False
        lease = self._leases.active_lease(lease_id)
        if lease is None:
            return False
        if channel and lease.channel != channel:
            return False
        if runtime_id and lease.runtime_id != runtime_id:
            return False
        runtime = self._pool.get(lease.runtime_id)
        if runtime is None or runtime.closed or runtime.closing:
            return False
        return True

    # -- estado --------------------------------------------------------------
    def providers(self) -> list[dict]:
        return provider_catalog(model_path=None, mediapipe_model_path=self.model_path)

    def provider_real_available(self) -> bool:
        return any(p.get("name") == "mediapipe-pose-server" and p.get("available")
                   for p in self.providers())

    def model_loaded(self) -> bool:
        try:
            prov = build_provider("mediapipe", model_path=self.model_path)
            info = prov.info()
            try:
                prov.close()
            except Exception:  # noqa: BLE001
                pass
            return bool(info.available)
        except Exception:  # noqa: BLE001
            return False

    def readiness(self) -> dict:
        model = model_state(self.model_path)
        real_ok = self.provider_real_available()
        loaded = self.model_loaded() if real_ok else False
        reasons = []
        if not real_ok:
            reasons.append("provider_real_unavailable")
        if not model.get("present"):
            reasons.append("model_missing")
        elif not model.get("hash_ok"):
            reasons.append("model_hash_mismatch")
        if not loaded:
            reasons.append("model_not_loaded")
        return {
            "service_active": True,
            "ready": not reasons,
            "reasons": reasons,
            "provider_real_available": real_ok,
            "model_configured": model["configured"],
            "model_present": model["present"],
            "model_hash_ok": model["hash_ok"],
            "model_sha256": model["sha256"],
            "model_loaded": loaded,
            "revision": self.revision,
            "fingerprint": self.revision_marker.get("fingerprint"),
            "cameras_configured": bool(self.resolver.configured()),
        }

    def _lease_view(self, lease) -> dict:
        runtime = self._pool.get(lease.runtime_id)
        return {
            "lease_id": lease.lease_id,
            "runtime_id": lease.runtime_id,
            "channel": lease.channel,
            "expires_at_s": lease.expires_at_s,
            "ttl_s": lease.ttl_s,
            "heartbeat_interval_s": lease.heartbeat_interval_s,
            "runtime_present": runtime is not None and not runtime.closed,
        }

    def status(self) -> dict:
        # Solo leases activas (existe y expires_at_s > now); una lease vencida no
        # se presenta como activa aunque el reaper aun no la haya limpiado.
        leases = [self._lease_view(l) for l in self._leases.active_leases()]
        runtimes = []
        for rt in self._pool.all():
            if rt.closed or rt.closing:
                continue
            runtimes.append({
                "runtime_id": rt.session_id,
                "runtime_key": {
                    "scope": rt.scope, "instance": rt.instance,
                    "camera_id": rt.camera_id, "source_kind": rt.source_kind,
                    "provider": rt.provider_info.get("name"),
                    "profile": rt.profile_id,
                },
                "channel": rt.channel,
                "camera": rt.camera,
                "source_kind": rt.source_kind,
                "source_real": bool(rt.source_real),
                "source_state": self._source_state(rt),
                "provider": rt.provider_info.get("name"),
                "profile_id": rt.profile_id,
                "profile_version": rt.profile_version,
                "active_leases": len(self._leases.leases_for_runtime(
                    rt.session_id, active_only=True)),
            })
        return {
            "schema": "josvision.runtime-service/2",
            "readiness": self.readiness(),
            "camera_sources": self.resolver.sources(),
            "providers": self.providers(),
            "profiles": [profile_summary(p) for p in DEFAULT_PROFILES.values()],
            "transport": {"connections": self.transport.status()["connections"],
                          "port": self.transport.port, "path": "/ws"},
            "runtimes": runtimes,
            "leases": leases,
            "sessions": leases,  # compat: cada sesion es una lease
            "lease_policy": {
                "ttl_s": self._leases.ttl_s,
                "heartbeat_interval_s": self._leases.heartbeat_interval_s,
                "grace_s": self._leases.grace_s,
            },
        }

    @staticmethod
    def _source_state(runtime_or_entry) -> str:
        try:
            src = getattr(runtime_or_entry, "source", None)
            if src is None:
                src = runtime_or_entry["source"]
            return str(src.status().get("state") or "")
        except Exception:  # noqa: BLE001
            return ""

    # -- payloads ------------------------------------------------------------
    def _transport_payload(self, lease, now_s: Optional[float] = None) -> dict:
        runtime = self._pool.get(lease.runtime_id)
        channel = lease.channel if runtime is None else runtime.channel
        runtime_id = lease.runtime_id
        now = self._clock_s() if now_s is None else float(now_s)
        ticket = make_token(self._signing_key, channel, now,
                            window_s=self._token_window_s,
                            lease_id=lease.lease_id, runtime_id=runtime_id)
        return {
            "path": "/ws", "port": self.transport.port, "channel": channel,
            "lease_id": lease.lease_id, "runtime_id": runtime_id,
            "ticket": ticket, "mode": "video", "protocol": "JVR1",
            "token_window_s": self._token_window_s,
        }

    def _runtime_key_public(self, runtime) -> dict:
        return {
            "scope": runtime.scope, "instance": runtime.instance,
            "camera_id": runtime.camera_id, "source_kind": runtime.source_kind,
            "provider": runtime.provider_info.get("name"),
            "profile": runtime.profile_id,
        }

    def _lease_payload(self, lease, runtime, *, include_status: bool = True) -> dict:
        now = self._clock_s()
        source_state = self._source_state(runtime)
        out = {
            "lease_id": lease.lease_id,
            "session_id": lease.lease_id,  # compat con clientes que usaban session_id
            "runtime_id": runtime.session_id,
            "runtime_key": self._runtime_key_public(runtime),
            "channel": runtime.channel,
            "scope": runtime.scope,
            "camera": runtime.camera,
            "source_kind": runtime.source_kind,
            "source_real": bool(runtime.source_real),
            "profile_id": runtime.profile_id,
            "profile_version": runtime.profile_version,
            "provider": runtime.provider_info,
            "transport": self._transport_payload(lease, now),
            "heartbeat_interval_s": lease.heartbeat_interval_s,
            "ttl_s": lease.ttl_s,
            "expires_at_s": lease.expires_at_s,
            "runtime": {
                "runtime_id": runtime.session_id,
                "state": "running" if not (runtime.closed or runtime.closing) else "closed",
                "source_state": source_state,
                "active_leases": len(self._leases.leases_for_runtime(
                    runtime.session_id, active_only=True)),
            },
            "source": {
                "kind": runtime.source_kind,
                "real": bool(runtime.source_real),
                "state": source_state,
            },
        }
        if include_status:
            out["status"] = self.runtime_summary(runtime)
        return out

    # -- resumen y metricas de un runtime -----------------------------------
    def _presentation_stats(self, runtime) -> dict:
        channel = runtime.channel
        transport = runtime.transport
        reports: list[dict] = []
        if transport is not None and channel:
            try:
                reports = transport.presentation_reports(channel)
            except Exception:  # noqa: BLE001
                reports = []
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
            t = r.get("_received_s")
            if not isinstance(t, (int, float)) or isinstance(t, bool):
                continue
            valid.append((float(t), seq, fid))
        valid.sort()
        visual_fps = None
        if len(valid) >= 2:
            span = valid[-1][0] - valid[0][0]
            if span > 0.05:
                visual_fps = round((len(valid) - 1) / span, 3)
        recent = [v for v in valid if v[0] >= valid[-1][0] - 2.0] if valid else []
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
            "age_s": (round(self._clock_s() - last[0], 3) if last else None),
        }

    def _distributed_frames(self, runtime) -> int:
        transport = runtime.transport
        channel = runtime.channel
        if transport is None or not channel:
            return 0
        try:
            stats = transport.channel_stats(channel)
        except Exception:  # noqa: BLE001
            return 0
        return int(sum(int(s.get("video_sent") or 0) for s in stats.get("subscribers") or []))

    def runtime_summary(self, runtime) -> dict:
        st = runtime.engine.status()
        proc = st.get("processing") or {}
        latency = st.get("latency") or {}
        internal = latency.get("internal") or {}
        counters = proc.get("counters") or {}
        presentation = self._presentation_stats(runtime)
        distributed = self._distributed_frames(runtime)
        duration_s = max(0.0, self._clock_s() - float(runtime.started_at_s))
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
        source_state = (st.get("source") or {}).get("state")
        return {
            "runtime_id": runtime.session_id,
            "session_id": runtime.session_id,
            "channel": runtime.channel,
            "scope": runtime.scope,
            "instance": runtime.instance,
            "camera_id": runtime.camera_id,
            "camera": runtime.camera,
            "source_kind": runtime.source_kind,
            "source_real": bool(runtime.source_real),
            "provider": proc.get("provider") or runtime.provider_info,
            "profile": st.get("profile") or {"id": runtime.profile_id,
                                             "version": runtime.profile_version},
            "profile_id": runtime.profile_id,
            "profile_version": runtime.profile_version,
            "revision": runtime.revision or (st.get("engine") or {}).get("revision"),
            "metrics": metrics,
            "diagnostics": {
                "confirmed": diag.get("confirmed") or [],
                "suspected": diag.get("suspected") or [],
            },
            "coverage_state": (st.get("coverage") or {}).get("state"),
            "timing_known": (st.get("source") or {}).get("timing_known"),
            "presentation": presentation,
            "counts": {
                "frames_published": counters.get("frames_published"),
                "frames_distributed": distributed,
                "frames_presented": presentation.get("frames_presented"),
                "frames_expired": counters.get("frames_expired"),
                "frames_dropped": counters.get("frames_dropped"),
                "frames_replaced": counters.get("frames_replaced"),
                "frames_mismatch": counters.get("frames_mismatch"),
            },
            "source_status": st.get("source"),
            "source_state": source_state,
            "source_connected": source_state in ("streaming", "connected", "running"),
            "verdict": st.get("verdict"),
            "duration_s": round(duration_s, 2),
            "active_leases": len(self._leases.leases_for_runtime(
                runtime.session_id, active_only=True)),
            "closed": bool(runtime.closed),
        }

    # -- creacion de leases --------------------------------------------------
    @staticmethod
    def _normalize_request(body: dict) -> dict:
        camera = body.get("camera") if isinstance(body.get("camera"), dict) else {}
        source_req = body.get("source") if isinstance(body.get("source"), dict) else {}
        profile_id = str(body.get("profile") or "GENERAL_REALTIME")
        provider_kind = str(body.get("provider") or "auto").strip().lower()
        diagnostic = bool(body.get("diagnostic") or source_req.get("diagnostic"))
        return {"camera": camera, "source_req": source_req, "profile_id": profile_id,
                "provider_kind": provider_kind, "diagnostic": diagnostic}

    def _prepare(self, body: dict) -> dict:
        req = self._normalize_request(body)
        camera = req["camera"]
        source_req = req["source_req"]
        profile_id = req["profile_id"]
        provider_kind = req["provider_kind"]
        diagnostic = req["diagnostic"]

        scope = str(camera.get("source") or "lab")
        instance = str(camera.get("instance") or scope)
        camera_id = str(camera.get("id") or "")
        if not camera_id:
            raise ValueError("camera_incomplete: falta id")

        # El navegador nunca dicta URL ni kind arbitrario: el kind explicito solo
        # puede ser synthetic (banco diagnostico) o coincidir con el resuelto por
        # el servidor para la identidad de camara. Ningun tipo se coerciona.
        requested_kind = str(source_req.get("kind") or "").strip().lower()
        if requested_kind and requested_kind not in SOURCE_FACTORIES:
            raise ValueError(
                f"unknown_source_kind: tipo de fuente no soportado {requested_kind!r} "
                f"(disponibles: {sorted(SOURCE_FACTORIES)})")
        synthetic = requested_kind == "synthetic"
        resolved = None
        if synthetic:
            if not diagnostic:
                raise ValueError("synthetic_requires_diagnostic: el banco sintetico exige diagnostic=true")
            source_real = False
            source_kind = "synthetic"
        else:
            resolved = self.resolver.resolve(camera)
            instance = str(resolved.get("instance") or instance)
            resolved_kind = str(resolved.get("kind") or "").strip().lower()
            if not resolved_kind:
                raise ValueError(
                    "source_kind_missing: el resolver no indico el tipo real de fuente")
            if resolved_kind not in SOURCE_FACTORIES:
                raise ValueError(
                    f"unknown_source_kind: tipo de fuente resuelto no soportado {resolved_kind!r} "
                    f"(disponibles: {sorted(SOURCE_FACTORIES)})")
            if requested_kind and requested_kind != resolved_kind:
                raise ValueError(
                    f"source_kind_mismatch: pedido {requested_kind!r} pero resuelto "
                    f"{resolved_kind!r}")
            if resolved_kind == "synthetic" and not diagnostic:
                raise ValueError(
                    "synthetic_requires_diagnostic: el banco sintetico exige diagnostic=true")
            source_kind = resolved_kind
            source_real = source_kind != "synthetic"

        is_simulated = provider_kind in ("simulated", "simulated-pose")
        if not is_simulated and provider_kind not in ("auto", "real", "mediapipe"):
            raise ValueError(f"proveedor desconocido: {provider_kind!r}")

        profile = get_profile(profile_id)
        provider_name = canonical_provider_name(provider_kind)
        runtime_key = make_runtime_key(
            scope=scope, instance=instance, camera_id=camera_id,
            source_kind=source_kind, provider=provider_name, profile=profile["id"])
        return {
            **req, "scope": scope, "instance": instance, "camera_id": camera_id,
            "synthetic": synthetic, "resolved": resolved,
            "source_real": source_real, "source_kind": source_kind,
            "is_simulated": is_simulated, "profile": profile,
            "provider_name": provider_name, "runtime_key": runtime_key,
        }

    @staticmethod
    def _resolved_source_kwargs(source_kind: str, resolved: dict,
                                source_req: dict) -> dict:
        """Parametros de ``open_source`` para el kind real resuelto (generico)."""
        resolved = resolved or {}
        url = resolved.get("url")
        if source_kind in ("mjpeg_http", "snapshot", "rtsp_ffmpeg"):
            if not url:
                raise ValueError(
                    f"source_incomplete: falta url resuelta para {source_kind!r}")
            kw: dict = {"url": str(url)}
            if source_kind == "snapshot":
                interval = resolved.get("interval_s")
                if interval is not None:
                    kw["interval_s"] = float(interval)
            elif source_kind == "rtsp_ffmpeg":
                for k in ("transport", "fps", "scale", "quality", "realtime_file"):
                    if resolved.get(k) is not None:
                        kw[k] = resolved[k]
            return kw
        if source_kind == "file_video":
            path = resolved.get("path") or url
            if not path:
                raise ValueError("source_incomplete: falta path resuelto para file_video")
            kw = {"path": str(path)}
            for k in ("origin_mode", "realtime", "loop", "fps_override"):
                if resolved.get(k) is not None:
                    kw[k] = resolved[k]
            return kw
        if source_kind == "usb":
            kw = {"device": int(resolved.get("device", 0) or 0)}
            for k in ("width", "height", "fps"):
                if resolved.get(k) is not None:
                    kw[k] = resolved[k]
            return kw
        raise ValueError(f"unknown_source_kind: tipo de fuente no soportado {source_kind!r}")

    def _make_factory(self, prepared: dict) -> Callable[[], CameraRuntime]:
        scope = prepared["scope"]
        instance = prepared["instance"]
        camera_id = prepared["camera_id"]
        camera = prepared["camera"]
        source_kind = prepared["source_kind"]
        source_real = prepared["source_real"]
        source_req = prepared["source_req"]
        resolved = prepared["resolved"]
        profile = prepared["profile"]
        synthetic = prepared["synthetic"]
        is_simulated = prepared["is_simulated"]

        def factory() -> CameraRuntime:
            provider = None
            source = None
            try:
                if is_simulated:
                    provider = SimulatedPoseProvider()
                    provider_info = provider.info().as_dict()
                else:
                    provider = build_provider("mediapipe", model_path=self.model_path)
                    provider_info = provider.info().as_dict()
                    if not provider.info().available:
                        raise ProviderRequiredError(
                            f"mediapipe-pose-server: "
                            f"{provider.info().unavailable_reason or 'no disponible'}")
                session_id = "rts-" + uuid.uuid4().hex[:12]
                clock = LocalClock()
                if source_kind == "synthetic":
                    source = open_source(
                        "synthetic", scope=scope, camera_id=camera_id,
                        session_id=session_id,
                        fps=float(source_req.get("fps") or 30),
                        width=int(source_req.get("width") or 320),
                        height=int(source_req.get("height") or 240),
                        fmt=str(source_req.get("fmt") or "jpeg"),
                        origin="known", clock=clock)
                else:
                    # Abre la fuente con su kind REAL y solo parametros resueltos
                    # por el servidor (nunca URL arbitraria del cliente).
                    source_kwargs = self._resolved_source_kwargs(
                        source_kind, resolved, source_req)
                    source = open_source(
                        source_kind, scope=scope, camera_id=camera_id,
                        session_id=session_id, clock=clock, **source_kwargs)
                runtime = CameraRuntime.create(
                    key=prepared["runtime_key"], scope=scope, instance=instance,
                    camera_id=camera_id, camera=dict(camera),
                    source_kind=source_kind, source_real=source_real,
                    source=source, provider=provider, clock=clock, profile=profile,
                    provider_info=provider_info, revision=self.revision,
                    transport=self.transport, revision_marker=self.revision_marker,
                    session_id=session_id)
                return runtime
            except BaseException:
                # Limpieza: no dejar fuente/proveedor huerfanos si la creacion falla.
                if source is not None:
                    try:
                        source.stop()
                    except Exception:  # noqa: BLE001
                        pass
                if provider is not None:
                    try:
                        provider.close()
                    except Exception:  # noqa: BLE001
                        pass
                raise

        return factory

    def create_lease(self, body: dict) -> dict:
        prepared = self._prepare(body)
        factory = self._make_factory(prepared)
        lease, runtime = self._leases.acquire(key=prepared["runtime_key"],
                                              factory=factory)
        cam_name = prepared["camera"].get("name")
        if cam_name:
            runtime.camera["name"] = cam_name
        return self._lease_payload(lease, runtime)

    # Compat: el antiguo start_session creaba una sesion; ahora crea una lease.
    def start_session(self, body: dict) -> dict:
        payload = self.create_lease(body)
        return payload

    def get_lease(self, lease_id: str) -> Optional[dict]:
        # Una lease expirada se trata como inactiva aunque el reaper no la haya
        # limpiado fisicamente todavia.
        lease = self._leases.active_lease(lease_id)
        if lease is None:
            return None
        runtime = self._pool.get(lease.runtime_id)
        if runtime is None or runtime.closed or runtime.closing:
            # No debe quedar una lease activa apuntando a un runtime cerrado.
            return None
        return self._lease_payload(lease, runtime)

    def heartbeat_lease(self, lease_id: str) -> Optional[dict]:
        lease = self._leases.heartbeat(lease_id)
        if lease is None:
            return None
        runtime = self._pool.get(lease.runtime_id)
        if runtime is None or runtime.closed or runtime.closing:
            return None
        payload = self._lease_payload(lease, runtime, include_status=False)
        payload["ok"] = True
        payload["renewed"] = True
        return payload

    def ticket_lease(self, lease_id: str) -> Optional[dict]:
        lease = self._leases.ticket(lease_id)
        if lease is None:
            return None
        runtime = self._pool.get(lease.runtime_id)
        if runtime is None or runtime.closed or runtime.closing:
            return None
        return {
            "lease_id": lease.lease_id,
            "runtime_id": lease.runtime_id,
            "channel": runtime.channel,
            "expires_at_s": lease.expires_at_s,
            "transport": self._transport_payload(lease),
        }

    def release_lease(self, lease_id: str) -> dict:
        existed = self._leases.get(lease_id) is not None
        self._leases.release(lease_id)
        return {"ok": True, "lease_id": lease_id, "released": True,
                "already_released": not existed}

    # Compat: stop_session libera la lease (idempotente).
    def stop_session(self, lease_id: str) -> bool:
        self.release_lease(lease_id)
        return True

    def summary(self, lease_id: str) -> Optional[dict]:
        data = self.get_lease(lease_id)
        if data is None:
            return None
        status = data.pop("status", None)
        if status is not None:
            data.update(status)
        return data

    def stop_all(self) -> None:
        try:
            self._leases.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._pool.stop()
        except Exception:  # noqa: BLE001
            pass
        self.transport.stop()

    # -- HTTP ----------------------------------------------------------------
    def make_http(self, host: str = "127.0.0.1", port: int = 8795) -> "ThreadingHTTPServer":
        manager = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def _json(self, code: int, obj: dict):
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return {}
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    obj = json.loads(raw.decode("utf-8") or "{}")
                    return obj if isinstance(obj, dict) else {}
                except Exception:  # noqa: BLE001
                    return {}

            def _path(self) -> str:
                return self.path.split("?", 1)[0]

            def do_GET(self):
                path = self._path()
                if path == "/healthz":
                    self._json(200, {"ok": True, "service_active": True})
                elif path == "/readyz":
                    r = manager.readiness()
                    self._json(200 if r["ready"] else 503, r)
                elif path == "/status":
                    self._json(200, manager.status())
                elif path == "/v1/leases":
                    self._json(200, {
                        "ok": True,
                        "leases": [manager._lease_view(l)
                                   for l in manager._leases.active_leases()],
                        "runtimes": [
                            {"runtime_id": rt.session_id, "channel": rt.channel}
                            for rt in manager._pool.all()
                            if not rt.closed and not rt.closing
                        ],
                        "transport": {"port": manager.transport.port,
                                      "path": "/ws"},
                    })
                elif path.startswith("/v1/leases/"):
                    lease_id = path[len("/v1/leases/"):].strip("/")
                    out = manager.get_lease(lease_id)
                    if out is None:
                        self._json(404, {"error": {"code": "LEASE_UNKNOWN"}})
                    else:
                        self._json(200, out)
                elif path.startswith("/v1/runtimes/"):
                    rid = path[len("/v1/runtimes/"):].strip("/")
                    rt = manager._pool.get(rid)
                    if rt is None:
                        self._json(404, {"error": {"code": "RUNTIME_UNKNOWN"}})
                    else:
                        self._json(200, manager.runtime_summary(rt))
                elif path.startswith("/sessions/"):
                    sid = path[len("/sessions/"):].strip("/")
                    s = manager.summary(sid)
                    if s is None:
                        self._json(404, {"error": {"code": "SESSION_UNKNOWN"}})
                    else:
                        self._json(200, s)
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

            def do_POST(self):
                path = self._path()
                if path.startswith("/v1/leases/") and path.endswith("/heartbeat"):
                    lease_id = path[len("/v1/leases/"):-len("/heartbeat")].strip("/")
                    out = manager.heartbeat_lease(lease_id)
                    if out is None:
                        self._json(404, {"error": {"code": "LEASE_EXPIRED"}})
                    else:
                        self._json(200, out)
                elif path.startswith("/v1/leases/") and path.endswith("/ticket"):
                    lease_id = path[len("/v1/leases/"):-len("/ticket")].strip("/")
                    out = manager.ticket_lease(lease_id)
                    if out is None:
                        self._json(404, {"error": {"code": "LEASE_EXPIRED"}})
                    else:
                        self._json(200, {**out, "ok": True})
                elif path.startswith("/v1/leases/"):
                    self._json(404, {"error": {"code": "NOT_FOUND"}})
                elif path == "/v1/leases" or path == "/sessions":
                    try:
                        out = manager.create_lease(self._body())
                    except CameraSourceError as exc:
                        self._json(400, {"error": {"code": exc.code, "message": exc.message}})
                    except SourceError as exc:
                        self._json(400, {"error": {"code": getattr(exc, "code", "SOURCE_ERROR"),
                                                   "message": str(exc)}})
                    except ProviderRequiredError as exc:
                        self._json(503, {"error": {"code": exc.code, "message": str(exc)}})
                    except ValueError as exc:
                        code = ("CAMERA_UNKNOWN" if str(exc).startswith("instance_not_configured")
                                else "CONFIG_INVALID")
                        self._json(400, {"error": {"code": code, "message": str(exc)}})
                    except RuntimeError as exc:
                        if "CAPACITY_EXCEEDED" in str(exc):
                            self._json(429, {"error": {"code": "CAPACITY_EXCEEDED",
                                                       "message": str(exc)}})
                        else:
                            self._json(500, {"error": {"code": "INTERNAL",
                                                       "message": f"{type(exc).__name__}: {exc}"}})
                    except Exception as exc:  # noqa: BLE001
                        self._json(500, {"error": {"code": "INTERNAL",
                                                   "message": f"{type(exc).__name__}: {exc}"}})
                    else:
                        if path == "/sessions":
                            self._json(200, {"ok": True, "session": out})
                        else:
                            self._json(200, {**out, "ok": True})
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

            def do_DELETE(self):
                path = self._path()
                if path.startswith("/v1/leases/"):
                    lease_id = path[len("/v1/leases/"):].strip("/")
                    out = manager.release_lease(lease_id)
                    self._json(200, out)
                elif path.startswith("/sessions/"):
                    sid = path[len("/sessions/"):].strip("/")
                    manager.release_lease(sid)
                    self._json(200, {"ok": True, "stopped": sid})
                else:
                    self._json(404, {"error": {"code": "NOT_FOUND"}})

        srv = ThreadingHTTPServer((host, int(port)), H)
        srv.daemon_threads = True
        return srv


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Servicio gestor de sesiones JosVision Runtime")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8795)
    ap.add_argument("--model", default=os.environ.get("JOSVISION_MEDIAPIPE_MODEL") or None)
    ap.add_argument("--revision", default=os.environ.get("JOSVISION_RUNTIME_REVISION", ""))
    ap.add_argument("--revision-file", default=os.environ.get("JOSVISION_RUNTIME_REVISION_FILE", ""))
    ap.add_argument("--run-seconds", type=float, default=0.0)
    ap.add_argument("--lease-ttl", type=float,
                    default=float(os.environ.get("JOSVISION_LEASE_TTL_S", "6")))
    ap.add_argument("--lease-heartbeat", type=float,
                    default=float(os.environ.get("JOSVISION_LEASE_HEARTBEAT_S", "2")))
    ap.add_argument("--lease-grace", type=float,
                    default=float(os.environ.get("JOSVISION_LEASE_GRACE_S", "5")))
    args = ap.parse_args(argv)
    if args.host != "127.0.0.1":
        print(json.dumps({"ok": False, "error": "solo loopback"}), file=sys.stderr)
        return 2

    marker = {}
    try:
        marker = RuntimeMarker.capture(os.getcwd(), ["packages/josvision-runtime/src/josvision_runtime"],
                                       component="josvision-runtime").as_dict()
    except Exception:  # noqa: BLE001
        marker = {}
    manager = SessionManager(
        model_path=args.model, revision=args.revision, revision_marker=marker,
        lease_ttl_s=args.lease_ttl, lease_heartbeat_interval_s=args.lease_heartbeat,
        lease_grace_s=args.lease_grace)
    httpd = manager.make_http("127.0.0.1", args.port)
    ready = manager.readiness()
    if args.revision_file and ready["ready"]:
        write_marker(args.revision_file, {**marker, "config": {
            "model": args.model, "port": args.port, "mode": "manager"}})
    print(json.dumps({"ok": True, "service": "rf-josvision-runtime", "port": args.port,
                      "readiness": ready, "revision": args.revision}, ensure_ascii=False),
          flush=True)

    stop = {"flag": False}

    def _sig(_s, _f):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    started = time.time()
    try:
        while not stop["flag"]:
            time.sleep(0.1)
            if args.run_seconds and time.time() - started >= args.run_seconds:
                break
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        manager.stop_all()
    return 0
