"""Motor de percepcion visual en tiempo real (orquestador del runtime).

Flujo:

    fuente -> captura continua -> (ultimo estado + historial acotado)
           -> planificador -> proveedor de inferencia
           -> asociacion estricta fotograma-resultado
           -> percepcion publicada (y distribucion opcional por transporte)

Funciona SIN navegador y SIN consumidores: una sesion autonoma sigue
capturando, infiriendo y midiendo aunque nadie este mirando. Los consumidores
lentos no afectan a la captura ni a la inferencia.
"""
from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from .buffers import FrameHistory, LatestSlot, ObservationHistory, StoredFrame
from .capture import CaptureLoop
from .diagnostics import (
    FrameCounters, Diagnostic, TimeSeries, diagnose, summarize, summarize_diagnostics,
)
from .inference import InferenceOutcome, PoseOutput, PoseProvider
from .profiles import evaluate_profile, get_profile, profile_summary
from .scheduler import PerceptionScheduler
from .sources import LocalClock, VideoSource
from .sync import FrameResultAssociator, PublishedPerception
from .timing import CoverageContract, FrameIdentity, US_PER_S, US_PER_MS, evaluate_coverage


@dataclass
class EngineConfig:
    scope: str
    session_id: str
    profile: str | dict = "GENERAL_REALTIME"
    workers: int = 1
    provider_key: str = "simulated"
    channel: Optional[str] = None
    history_max_age_us: int = 2_000_000
    history_max_count: int = 32
    history_max_bytes: int = 8 * 1024 * 1024
    observation_max_age_us: int = 10_000_000
    observation_max_count: int = 4096
    payload_cache: int = 64
    revision: str = ""
    component: str = "josvision-runtime"


class RealtimeEngine:
    def __init__(self, source: VideoSource, provider: PoseProvider, *,
                 config: EngineConfig, scheduler: Optional[PerceptionScheduler] = None,
                 transport=None, clock: Optional[LocalClock] = None,
                 on_perception: Optional[Callable[[PublishedPerception], None]] = None,
                 events_provider: Optional[Callable[[PublishedPerception], list]] = None,
                 revision_marker: Optional[dict] = None):
        self.source = source
        self.provider = provider
        self.config = config
        self.profile = get_profile(config.profile) if isinstance(config.profile, str) else config.profile
        self.clock = clock or source.clock
        self.transport = transport
        self.on_perception = on_perception
        self.events_provider = events_provider
        self.revision_marker = dict(revision_marker or {})
        self.channel = config.channel or f"{config.scope}:{source.camera_id}"

        self.counters = FrameCounters()
        self.history = FrameHistory(max_age_us=config.history_max_age_us,
                                    max_count=config.history_max_count,
                                    max_bytes=config.history_max_bytes)
        self.observations = ObservationHistory(max_age_us=config.observation_max_age_us,
                                               max_count=config.observation_max_count)
        self.latest_perception: dict[tuple, PublishedPerception] = {}
        self._payload_cache: "OrderedDict[str, tuple[FrameIdentity, bytes]]" = OrderedDict()
        self._last_seq: dict[tuple, int] = {}
        self._last_generation: dict[tuple, int] = {}
        self._frame_times: dict[tuple, deque] = {}
        self._lock = threading.Lock()

        # Series de latencia (ms) y sus relojes
        self.lat_internal = TimeSeries(short_s=2.0, recent_s=10.0)
        self.lat_source_age = TimeSeries(short_s=2.0, recent_s=10.0)
        self.lat_inference = TimeSeries(short_s=2.0, recent_s=10.0)
        self.lat_result_age = TimeSeries(short_s=2.0, recent_s=10.0)

        self.associator = FrameResultAssociator(
            max_age_us=int(self.profile["max_age_ms"] * US_PER_MS),
            min_quality=float(self.profile.get("min_quality", 0.5)),
            required_capabilities=tuple(c for c in self.profile["required_capabilities"]
                                        if c == "body.pose2d"),
        )
        self.providers = {config.provider_key: provider}
        self.scheduler = scheduler or PerceptionScheduler(
            self.providers, clock=self.clock, workers=config.workers,
            on_result=self._on_result, on_error=self._on_error,
            on_dispatch=self._on_dispatch, on_dropped=self._on_dropped)
        self.scheduler.register_camera(source.scope, source.camera_id, source.session_id,
                                       provider_key=config.provider_key, profile=self.profile)
        self.capture = CaptureLoop(source, clock=self.clock, on_frame=self._on_frame,
                                   on_generation_change=self._on_generation_change)
        self._started = False
        self._started_at_us: Optional[int] = None
        self._events: list[dict] = []
        self._blocking_errors: list[str] = []
        self._frame_not_selected = 0

    # -- ciclo ---------------------------------------------------------------
    def start(self) -> "RealtimeEngine":
        if self._started:
            return self
        self._started_at_us = self.clock.now_us()
        self.source.start()
        self.scheduler.start()
        self.capture.start()
        self._started = True
        return self

    def stop(self) -> None:
        self._started = False
        self.capture.stop()
        self.scheduler.stop()
        try:
            self.source.stop()
        finally:
            pass

    def close(self) -> None:
        try:
            self.stop()
        finally:
            try:
                self.provider.close()
            except Exception:  # noqa: BLE001
                pass

    # -- captura -> planificador --------------------------------------------
    def _on_frame(self, stored: StoredFrame) -> None:
        ident = stored.identity
        key = ident.source_key
        with self._lock:
            last_seq = self._last_seq.get(key)
            last_gen = self._last_generation.get(key)
            skipped = 0
            if last_gen is not None and ident.generation != last_gen:
                # nueva generacion: contadores de secuencia reiniciados
                last_seq = None
            if last_seq is not None and ident.seq > last_seq + 1:
                skipped = ident.seq - last_seq - 1
            self._last_seq[key] = ident.seq
            self._last_generation[key] = ident.generation
        now = self.clock.now_us()
        self.counters.inc("frames_source_received", 1 + skipped)
        self.counters.inc("frames_unique", 1 + skipped)
        self.counters.inc("frames_decoded", 1 + skipped)
        if skipped:
            self.counters.inc("frames_replaced", skipped)
        self.history.add(stored, now)
        self._cache_payload(ident, stored.payload or b"")
        # fuente -> metricas de entrada
        times = self._frame_times.setdefault(key, deque())
        times.append(ident.t_recv_us)
        while times and times[0] < ident.t_recv_us - 2 * US_PER_S:
            times.popleft()
        if ident.origin_known:
            age = ident.origin_age_us(now, self.clock.domain)
            if age is not None:
                self.lat_source_age.add(now, age / 1000.0)
        status = self.scheduler.submit(ident, stored.payload or b"", ident.fmt,
                                       ident.width, ident.height)
        if status == "queued":
            self.counters.inc("frames_selected")
        elif status == "queued_replaced":
            # el pendiente anterior se descarta y el nuevo queda seleccionado
            self.counters.inc("frames_selected")
            self.counters.inc("frames_dropped")
        elif status in ("rate_limited", "superseded", "expired_before_queue"):
            # nunca llego a seleccionarse: sustituido por la politica de ultimo estado
            self.counters.inc("frames_replaced")
            self._note_blocking(f"drop:{status}")
        elif status in ("not_registered", "no_payload"):
            self.counters.inc("frames_replaced")
            self._note_blocking(f"submit:{status}")
        elif status == "dedup":
            pass  # mismo fotograma ya contabilizado: no suma un fotograma nuevo

    def _on_dropped(self, identity: FrameIdentity, reason: str, was_selected: bool) -> None:
        """Descartes ocurridos en el planificador (p. ej. plazo vencido en cola).

        Las sustituciones de ``submit`` ya se contabilizan a partir del estado
        devuelto; aqui solo se anota lo que no pasa por ``_on_frame``.
        """
        if not was_selected:
            return
        self.counters.inc("frames_dropped")
        self._note_blocking(f"drop:{reason}")

    def _cache_payload(self, ident: FrameIdentity, payload: bytes) -> None:
        with self._lock:
            self._payload_cache[ident.frame_id] = (ident, payload)
            while len(self._payload_cache) > self.config.payload_cache:
                self._payload_cache.popitem(last=False)

    def _payload_for(self, frame_id: str) -> Optional[tuple[FrameIdentity, bytes]]:
        with self._lock:
            return self._payload_cache.get(frame_id)

    def _on_generation_change(self, old_gen: int, new_gen: int) -> None:
        key = (self.source.scope, self.source.camera_id, self.source.session_id)
        self.associator.on_generation_change(key)
        with self._lock:
            self.history.purge_generation(new_gen)
            self._last_seq.pop(key, None)
            self._frame_times.pop(key, None)
        self._note_blocking(f"generation_change:{old_gen}->{new_gen}")

    # -- planificador -> resultados -----------------------------------------
    def _on_dispatch(self, identity: FrameIdentity) -> None:
        self.counters.inc("frames_inference_started")
        now = self.clock.now_us()
        # El objetivo p95 NO es un deadline de descarte: un resultado que supera
        # la meta p95 sigue siendo valido mientras el fotograma no haya caducado
        # (``max_age_ms``). El p95 se evalua como metrica del perfil.
        freshness_ms = self.profile.get("max_age_ms")
        deadline = identity.t_recv_us + int(float(freshness_ms) * 1000) \
            if freshness_ms else None
        self.associator.expect(identity, expected_at_us=now, deadline_us=deadline)

    def _on_result(self, outcome: InferenceOutcome) -> None:
        self.counters.inc("frames_inference_completed")
        now = self.clock.now_us()
        self.lat_inference.add(now, outcome.inference_us / 1000.0)
        result = self.associator.submit(outcome, now_us=now)
        if not result.accepted:
            if result.reason in ("expired", "deadline_exceeded"):
                self.counters.inc("frames_expired")
            elif result.reason == "mismatch":
                self.counters.inc("frames_mismatch")
                self.counters.inc("frames_result_dropped")
            elif result.reason == "out_of_order":
                self.counters.inc("frames_out_of_order_results")
                self.counters.inc("frames_result_dropped")
            else:
                self.counters.inc("frames_result_dropped")
            return
        perception = result.perception
        assert perception is not None
        self.counters.inc("frames_published")
        key = (outcome.scope, outcome.camera_id, outcome.session_id)
        with self._lock:
            self.latest_perception[key] = perception
        if perception.age_us is not None:
            self.lat_result_age.add(now, perception.age_us / 1000.0)
        internal_us = max(0, now - outcome.t_recv_us)
        self.lat_internal.add(now, internal_us / 1000.0)
        self._publish(perception, outcome, now)
        if self.on_perception is not None:
            try:
                self.on_perception(perception)
            except Exception:  # noqa: BLE001
                pass

    def _on_error(self, identity: FrameIdentity, code: str) -> None:
        self.counters.inc("frames_inference_failed")
        self.counters.inc("frames_failed")
        self.associator.cancel(identity.frame_id, reason="inference_failed")
        self._note_blocking(f"inference_error:{code}")

    def _note_blocking(self, note: str) -> None:
        with self._lock:
            self._blocking_errors.append(note)
            if len(self._blocking_errors) > 64:
                self._blocking_errors = self._blocking_errors[-64:]

    def _publish(self, perception: PublishedPerception, outcome: InferenceOutcome, now_us: int) -> None:
        ident = perception.frame
        if ident is None:
            return
        observation = {
            "schema": "josvision.observation/1", "frame_id": ident.frame_id,
            "scope": ident.scope, "camera_id": ident.camera_id,
            "session_id": ident.session_id, "generation": ident.generation,
            "seq": ident.seq, "t_origin_us": ident.t_origin_us,
            "origin_clock": ident.origin_clock, "t_err_us": ident.t_err_us,
            "t_recv_us": ident.t_recv_us, "recv_clock": ident.recv_clock,
            "t_pub_us": now_us, "clock": self.clock.domain,
            "width": ident.width, "height": ident.height, "fmt": ident.fmt,
            "pose": {"status": outcome.pose.status, "reason": outcome.pose.reason,
                     "quality": outcome.pose.quality, "detected": outcome.pose.detected,
                     "joints": outcome.pose.joints},
            "provider": {"name": outcome.pose.provider, "is_real": outcome.pose.is_real,
                         "key": outcome.provider_key},
            "valid": perception.valid, "reason": perception.reason,
            "quality": perception.quality,
        }
        self.observations.add({**observation, "obs_id": ident.frame_id,
                               "t_origin_us": ident.t_origin_us if ident.t_origin_us is not None
                               else ident.t_recv_us,
                               "_size": 512}, now_us=now_us)
        events = []
        if self.events_provider is not None:
            try:
                events = list(self.events_provider(perception) or [])
            except Exception:  # noqa: BLE001
                events = []
        for ev in events:
            with self._lock:
                self._events.append(ev)
                if len(self._events) > 256:
                    self._events = self._events[-256:]
        if self.transport is not None:
            meta = {
                "v": 1, "type": "frame", "channel": self.channel,
                "frame": ident.as_dict(), "pose": observation["pose"],
                "provider": observation["provider"],
                "t_pub_us": now_us, "server_clock": self.clock.domain,
                "valid": perception.valid, "reason": perception.reason,
                "quality": perception.quality,
            }
            cached = self._payload_for(ident.frame_id)
            if cached is not None and ident.fmt == "jpeg":
                self.transport.publish_frame(self.channel, meta, cached[1])
            else:
                self.transport.publish_observation(self.channel, observation)
            for ev in events:
                self.transport.publish_event(self.channel, ev)

    # -- estado y diagnostico ------------------------------------------------
    def perception_now(self) -> PublishedPerception:
        key = (self.source.scope, self.source.camera_id, self.source.session_id)
        return self.associator.current(key, now_us=self.clock.now_us())

    def _coverage(self, now_us: int) -> dict:
        hist = self.profile["history"]
        contract = CoverageContract(
            min_rate_hz=float(hist["min_rate_hz"]),
            max_gap_us=int(float(hist["max_gap_ms"]) * US_PER_MS),
            max_age_us=int(float(hist["max_age_ms"]) * US_PER_MS),
            min_samples=int(hist.get("min_samples", 2)),
        )
        src = self.source.status()
        ev = self.observations.coverage(contract, now_us=self.clock.now_us(),
                                       source_lost=src.get("state") in ("disconnected", "failed"),
                                       inference_overload=self.scheduler.is_saturated())
        return ev.as_dict()

    def _input_fps(self) -> Optional[float]:
        key = (self.source.scope, self.source.camera_id, self.source.session_id)
        times = self._frame_times.get(key)
        if not times or len(times) < 2:
            return None
        times_list = list(times)
        span = times_list[-1] - times_list[0]
        if span <= 0:
            return None
        return round((len(times_list) - 1) / (span / US_PER_S), 3)

    def resources(self) -> dict:
        out = {
            "cpu_process_s": None, "memory_rss_bytes": None, "memory_rss_mb": None,
            "gpu": None, "gpu_memory": None, "limited": False, "limited_by": {},
            "source": "procfs" if os.path.exists("/proc/self/statm") else "unavailable",
        }
        try:
            t = os.times()
            out["cpu_process_s"] = round(t.user + t.system, 3)
        except OSError:
            pass
        try:
            with open("/proc/self/statm", encoding="ascii") as fh:
                parts = fh.read().split()
            rss_pages = int(parts[1])
            out["memory_rss_bytes"] = rss_pages * os.sysconf("SC_PAGE_SIZE")
            out["memory_rss_mb"] = round(out["memory_rss_bytes"] / (1024 * 1024), 2)
        except (OSError, ValueError, IndexError):
            pass
        return out

    def metrics_for_profile(self) -> dict:
        now = self.clock.now_us()
        sched = self.scheduler.stats()
        cam_key = ":".join((self.source.scope, self.source.camera_id, self.source.session_id))
        cam = sched["cameras"].get(cam_key, {})
        windows = self.lat_internal.all_windows(now, budget=self.profile.get("max_p95_ms"))
        recent = windows["recent"]
        agg = self.lat_result_age.all_windows(now)["recent"]
        age_ms = agg.get("max")
        cov = self._coverage(now)
        obs_max_gap = self.observations.max_gap_us()
        info = self.provider.info()
        latest = self.perception_now()
        return {
            "input_fps": self._input_fps(),
            "perception_fps": cam.get("achieved_fps"),
            "visual_fps": None,
            "p95_ms": recent.get("p95"), "p99_ms": recent.get("p99"),
            "max_ms": recent.get("max"),
            "max_age_ms": age_ms,
            "max_gap_ms": (obs_max_gap / 1000.0) if obs_max_gap is not None else None,
            "quality": latest.quality,
            "capabilities_present": list(info.capabilities) if info.available else [],
            "identity_mismatches": self.associator.counters().get("mismatches", 0),
            "expired_used": 0,
            "coverage_state": cov.get("state"),
            "source_timing_known": self.source.info().timing_support != "unknown",
        }

    def status(self) -> dict:
        now = self.clock.now_us()
        source_status = self.source.status()
        sched = self.scheduler.stats()
        assoc = self.associator.stats()
        budget = self.profile.get("max_p95_ms")
        internal = self.lat_internal.all_windows(now, budget=budget)
        recent_p95 = internal["recent"].get("p95")
        trend = internal["cumulative"].get("trend_per_s")
        accumulating = bool(
            trend is not None and trend > 20.0 and internal["growth_recent_ms"] is not None
            and internal["growth_recent_ms"] > 40.0
            and internal["recent"].get("n", 0) >= 3)
        source_age = self.lat_source_age.all_windows(now)
        result_age = self.lat_result_age.all_windows(now)
        inference = self.lat_inference.all_windows(now)
        latest = self.perception_now()
        metrics = self.metrics_for_profile()
        verdict = evaluate_profile(self.profile, metrics)
        snapshot = {
            "schema": "josvision.runtime-status/1",
            "profile": profile_summary(self.profile),
            "engine": {
                "component": self.config.component, "scope": self.source.scope,
                "session_id": self.source.session_id, "channel": self.channel,
                "profile": profile_summary(self.profile),
                "revision": (self.revision_marker or {}).get("revision", self.config.revision),
                "loaded_fingerprint": (self.revision_marker or {}).get("fingerprint"),
                "clock": self.clock.domain, "running": self._started,
                "uptime_us": (now - self._started_at_us) if self._started_at_us else 0,
                "blocking_errors": list(self._blocking_errors[-8:]),
            },
            "source": {
                **source_status,
                "info": self.source.info().as_dict(),
                "timing_known": self.source.info().timing_support != "unknown",
                "buffering_suspected": False,
            },
            "processing": {
                "provider": self.provider.info().as_dict(),
                "scheduler": sched,
                "perception_fps": metrics.get("perception_fps"),
                "input_fps": metrics.get("input_fps"),
                "inference_p95_ms": sched.get("inference_p95_ms"),
                "inference_p50_ms": sched.get("inference_p50_ms"),
                "inference_samples": sched.get("inference_samples"),
                "decode_p95_ms": None,
                "saturation": sched.get("saturation"),
                "overload_rejections": sched.get("overload_rejections"),
                "counters": self.counters.as_dict(),
                "history": self.history.stats(),
                "observations": self.observations.stats(),
                "payload_cache": len(self._payload_cache),
            },
            "synchronization": {
                "current": latest.as_dict(),
                "pending": assoc.get("pending"),
                "counters": assoc.get("counters"),
                "mismatches": assoc.get("counters", {}).get("mismatches", 0),
                "expired": assoc.get("counters", {}).get("expired", 0),
                "out_of_order": assoc.get("counters", {}).get("out_of_order", 0),
            },
            "latency": {
                "internal": internal["recent"],
                "internal_windows": internal,
                "source_age": source_age["recent"],
                "result_age": result_age["recent"],
                "inference": inference["recent"],
                "accumulating": accumulating,
                "transport": None,
                "render": None,
                "physical": None,
                "physical_status": "SIN MEDIR",
                "uncertainty_us": None,
            },
            "coverage": self._coverage(now),
            "resources": self.resources(),
            "verdict": verdict.as_dict(),
            "metrics": metrics,
        }
        diags = diagnose(snapshot)
        snapshot["diagnostics"] = summarize_diagnostics(diags)
        return snapshot

    def export_report(self) -> dict:
        """Informe tecnico exportable: sin imagenes, sin URLs, sin credenciales."""
        st = self.status()
        return {
            "schema": "josvision.runtime-report/1",
            "status": st,
            "profile": profile_summary(self.profile),
            "calibration_procedure": "docs/josvision/realtime/medicion-latencia.md",
            "counters": self.counters.as_dict(),
            "reconciliation": self.counters.reconcile(
                selected_pending=self.scheduler.stats().get("pending_total", 0),
                inference_inflight=self.scheduler.stats().get("inflight_total", 0),
            ),
        }

    def events(self) -> list[dict]:
        with self._lock:
            return list(self._events)
