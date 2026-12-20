"""Sesión: ciclo de vida, validación, distribución y consulta de estado (núcleo, síncrono)."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

from .arms import ArmAnalyzer, ArmConfig, ArmMetrics
from .errors import ContractError, SessionClosedError
from .timebase import Clock, VirtualClock, comparable
from .types import (CapabilityResult, Degradation, Event, Observation, StateView, Tick, KIND_POSE)

KNOWN_CAPABILITIES = ("observations", "arm.metrics", "arm.episodes")
PROFILES: Mapping[str, tuple] = {
    # Perfil de laboratorio de LAB00. Los perfiles reales (BodyArena, facial...) están descritos en
    # docs/josvision/arquitectura.md y se añadirán cuando existan consumidores reales.
    "lab.arms": ("observations", "arm.metrics", "arm.episodes"),
    "lab.minimal": ("observations",),
}


@dataclass(frozen=True)
class SessionConfig:
    session_id: str
    profile: str = "lab.arms"
    capabilities: tuple = ("observations",)
    ttl_us: int = 300_000                 # vigencia: edad <= ttl sigue siendo válida
    arm: ArmConfig = field(default_factory=ArmConfig)
    max_consumer_errors: int = 1          # al alcanzarlo el consumidor se retira
    max_diag_entries: int = 200

    def to_dict(self) -> dict:
        from dataclasses import asdict
        d = asdict(self)
        d["capabilities"] = list(self.capabilities)
        return d


class Consumer:
    """Base de consumidores. Todos los métodos son opcionales."""

    name = "consumer"
    needs: tuple = ("observations",)

    def on_sample(self, obs: Observation, ctx: "SampleContext") -> None: ...
    def on_event(self, event: Event) -> None: ...
    def on_degraded(self, notice: Degradation) -> None: ...
    def close(self, summary: Mapping[str, Any]) -> None: ...


@dataclass(frozen=True)
class SampleContext:
    now_us: int
    age_us: Optional[int]
    continuity: str
    arm: Optional[ArmMetrics] = None


@dataclass(frozen=True)
class IngestResult:
    status: str          # admitted | duplicate | rejected | stale
    code: str = ""
    detail: str = ""


class _Reg:
    def __init__(self, consumer: Consumer):
        self.consumer = consumer
        self.active = True
        self.errors = 0
        self.delivered = 0
        self.events = 0
        self.degraded = 0
        self.retired_reason: Optional[str] = None


@dataclass
class _TrackState:
    last_obs: Optional[Observation] = None
    last_seq: int = -1
    last_t: int = -1
    last_valid: Optional[Observation] = None
    seen: dict = field(default_factory=dict)       # obs_id -> content_key (ventana acotada)
    seen_order: deque = field(default_factory=deque)
    continuity: str = "unknown"
    expired_notified: bool = False


class Session:
    def __init__(self, config: SessionConfig, clock: Clock | None = None, writer=None):
        self.config = config
        self.clock = clock or VirtualClock()
        self.writer = writer
        for cap in config.capabilities:
            if cap not in KNOWN_CAPABILITIES:
                raise ContractError(f"capacidad desconocida '{cap}'", "unknown_capability")
        allowed = PROFILES.get(config.profile)
        if allowed is None:
            raise ContractError(f"perfil desconocido '{config.profile}'", "unknown_profile")
        self._allowed = allowed
        self._caps = tuple(c for c in config.capabilities if c in allowed)
        self._unavailable = {c: "not_in_profile" for c in config.capabilities if c not in allowed}
        self._arm: Optional[ArmAnalyzer] = None
        if "arm.metrics" in self._caps or "arm.episodes" in self._caps:
            self._arm = ArmAnalyzer(config.arm, episodes="arm.episodes" in self._caps)
        self._regs: list = []
        self._tracks: dict = {}
        self._recent: deque = deque(maxlen=1024)   # últimos eventos; el histórico completo va al escritor
        self.closed = False
        self.close_reason: Optional[str] = None
        self.diag = {
            "received": 0, "admitted": 0, "duplicates_identical": 0, "rejected": {}, "stale": 0,
            "seq_gaps": 0, "events_emitted": 0, "ticks": 0, "degradations": 0,
            "stage_calls": {"arm.metrics": 0}, "stage_time_ns": {"arm.metrics": 0},
            "consumer_errors": [], "entries": [], "max_age_us": 0,
        }

    # ------------------------------------------------------------------ capacidades / consumidores
    def capability(self, name: str) -> CapabilityResult:
        if name in self._caps:
            return CapabilityResult(name, True)
        if name in self._unavailable:
            return CapabilityResult(name, False, self._unavailable[name])
        if name in KNOWN_CAPABILITIES:
            return CapabilityResult(name, False, "not_requested_in_session")
        return CapabilityResult(name, False, "unknown_capability")

    def add_consumer(self, consumer: Consumer) -> CapabilityResult:
        """Registra un consumidor si todas sus capacidades están disponibles; si no, no lo registra."""
        self._check_open()
        for need in consumer.needs:
            r = self.capability(need)
            if not r.available:
                return CapabilityResult(need, False, r.reason)
        if any(r.consumer.name == consumer.name and r.active for r in self._regs):
            return CapabilityResult("name", False, "duplicate_consumer_name")
        self._regs.append(_Reg(consumer))
        return CapabilityResult("consumer:" + consumer.name, True)

    def remove_consumer(self, name: str, reason: str = "removed") -> bool:
        for r in self._regs:
            if r.consumer.name == name and r.active:
                self._retire(r, reason)
                return True
        return False

    def _retire(self, reg: _Reg, reason: str) -> None:
        if not reg.active:
            return
        reg.active, reg.retired_reason = False, reason
        try:
            reg.consumer.close(self._summary_light())
        except Exception as exc:  # noqa: BLE001
            self._diag_entry("consumer_close_error", reg.consumer.name, repr(exc))

    # ------------------------------------------------------------------ diagnóstico
    def _diag_entry(self, kind: str, who: str, detail: str, at_us: Optional[int] = None) -> None:
        e = self.diag["entries"]
        if len(e) < self.config.max_diag_entries:
            e.append({"kind": kind, "who": who, "detail": detail, "at_us": at_us})

    def _reject(self, code: str, detail: str) -> IngestResult:
        r = self.diag["rejected"]
        r[code] = r.get(code, 0) + 1
        self._diag_entry("rejected", code, detail, self.clock.now_us())
        return IngestResult("rejected", code, detail)

    def _check_open(self):
        if self.closed:
            raise SessionClosedError("la sesión está cerrada")

    # ------------------------------------------------------------------ entrada
    def ingest(self, item: Any) -> IngestResult:
        self._check_open()
        self.diag["received"] += 1
        if isinstance(item, Tick):
            self.advance_clock(item.t_us)
            return IngestResult("admitted", "tick")
        if isinstance(item, Mapping):
            try:
                item = Observation.from_dict(item)
            except ContractError as exc:
                return self._reject(exc.code, str(exc))
        if not isinstance(item, Observation):
            return self._reject("bad_type", f"se esperaba Observation, llegó {type(item).__name__}")
        obs = item
        key = obs.track_key()
        ts = self._tracks.get(key)
        if ts is None:
            ts = self._tracks[key] = _TrackState()

        # duplicados e inconsistencias
        ck = obs.content_key()
        prev = ts.seen.get(obs.obs_id)
        if prev is not None:
            if prev == ck:
                self.diag["duplicates_identical"] += 1
                return IngestResult("duplicate", "duplicate_identical")
            return self._reject("conflicting_duplicate", f"{obs.obs_id} repetido con contenido distinto")
        if ts.last_obs is not None:
            if obs.seq <= ts.last_seq:
                return self._reject("out_of_order", f"seq {obs.seq} <= {ts.last_seq}")
            if obs.clock == ts.last_obs.clock and obs.t_origin_us < ts.last_t:
                return self._reject("time_regression", f"t {obs.t_origin_us} < {ts.last_t}")
        if not comparable(obs.clock, self.clock.domain) and obs.t_recv_us is None:
            # relojes incompatibles: se admite como dato pero nunca se declara vigente
            pass

        # vigencia a la llegada: edad = ahora - origen (ahora = max(reloj, recepción))
        now = self.clock.now_us()
        if obs.t_recv_us is not None and obs.recv_clock == self.clock.domain:
            now = max(now, obs.t_recv_us)
        elif comparable(obs.clock, self.clock.domain):
            now = max(now, obs.t_origin_us)
        age = None
        if comparable(obs.clock, self.clock.domain):
            age = now - obs.t_origin_us
            self.diag["max_age_us"] = max(self.diag["max_age_us"], age)
            if age > self.config.ttl_us:
                self.diag["stale"] += 1
                self._notify_degraded(Degradation(now, obs.source_id, key, "stale_on_arrival",
                                                  detail=f"edad {age} µs > ttl {self.config.ttl_us} µs"))
                self._diag_entry("stale", obs.obs_id, f"age_us={age}", now)
                return IngestResult("stale", "stale_on_arrival", f"edad {age}")

        # admitida
        self.clock.advance_to(now)
        if ts.last_obs is not None and obs.seq > ts.last_seq + 1:
            self.diag["seq_gaps"] += 1
            ts.continuity = "gap"
            self._notify_degraded(Degradation(now, obs.source_id, key, "seq_gap",
                                              detail=f"{ts.last_seq}->{obs.seq}"))
        elif ts.last_obs is None:
            ts.continuity = "restarted" if obs.generation > 0 else "continuous"
        else:
            ts.continuity = "continuous"
        ts.last_obs, ts.last_seq, ts.last_t = obs, obs.seq, obs.t_origin_us
        ts.seen[obs.obs_id] = ck
        ts.seen_order.append(obs.obs_id)
        while len(ts.seen_order) > 512:
            ts.seen.pop(ts.seen_order.popleft(), None)
        ts.expired_notified = False
        usable_state = obs.status == "ok"
        if usable_state:
            ts.last_valid = obs
        self.diag["admitted"] += 1
        if self.writer:
            self.writer.write_sample(obs)

        metrics, events = None, []
        if self._arm is not None and obs.kind == KIND_POSE:
            t0 = time.perf_counter_ns()
            metrics, events = self._arm.feed(obs)
            self.diag["stage_time_ns"]["arm.metrics"] += time.perf_counter_ns() - t0
            self.diag["stage_calls"]["arm.metrics"] = self._arm.invocations
            if metrics.scale is None and metrics.scale_reason in ("shoulder_missing", "scale_unreliable"):
                self._notify_degraded(Degradation(now, obs.source_id, key, "scale_unavailable",
                                                  capability="arm.metrics", detail=metrics.scale_reason))
        ctx_arm = SampleContext(now, age, ts.continuity, metrics)
        ctx_plain = SampleContext(now, age, ts.continuity, None)
        for reg in list(self._regs):
            if not reg.active:
                continue
            self._call(reg, "on_sample", obs, ctx_arm if "arm.metrics" in reg.consumer.needs else ctx_plain)
            reg.delivered += 1
        self._emit(events)
        return IngestResult("admitted")

    # ------------------------------------------------------------------ eventos / entrega
    def _emit(self, events: Iterable[Event]) -> None:
        for ev in events:
            self.diag["events_emitted"] += 1
            self._recent.append(ev)
            if self.writer:
                self.writer.write_event(ev)
            for reg in list(self._regs):
                if reg.active and ("arm.episodes" in reg.consumer.needs):
                    self._call(reg, "on_event", ev)
                    reg.events += 1

    def _call(self, reg: _Reg, method: str, *args) -> None:
        try:
            getattr(reg.consumer, method)(*args)
        except Exception as exc:  # noqa: BLE001 - el consumidor no puede romper la sesión
            reg.errors += 1
            self.diag["consumer_errors"].append({"consumer": reg.consumer.name, "method": method,
                                                 "error": repr(exc), "at_us": self.clock.now_us()})
            if reg.errors >= self.config.max_consumer_errors:
                self._retire(reg, f"error_in_{method}")

    def _notify_degraded(self, notice: Degradation) -> None:
        self.diag["degradations"] += 1
        for reg in list(self._regs):
            if reg.active:
                reg.degraded += 1
                self._call(reg, "on_degraded", notice)

    def recent_events(self) -> list:
        """Últimos eventos emitidos (acotado a 1024)."""
        return list(self._recent)

    # ------------------------------------------------------------------ reloj y estado
    def advance_clock(self, t_us: int) -> int:
        """Avanza el reloj sin muestra nueva: dispara caducidad y cierre por falta de señal."""
        self._check_open()
        if isinstance(self.clock, VirtualClock):
            self.clock.advance_to(t_us)
        now = self.clock.now_us()
        self.diag["ticks"] += 1
        if self.writer:
            self.writer.write_tick(now)
        if self._arm is not None:
            self._emit(self._arm.tick(now, self.clock.domain))
        for key, ts in self._tracks.items():
            if ts.last_valid is not None and not ts.expired_notified and comparable(ts.last_valid.clock, self.clock.domain):
                if now - ts.last_valid.t_origin_us > self.config.ttl_us:
                    ts.expired_notified = True
                    self._notify_degraded(Degradation(now, key[1], key, "expired",
                                                      detail=f"edad {now - ts.last_valid.t_origin_us} µs"))
        return now

    def state(self, source_id: str, track_id: Optional[str] = None) -> StateView:
        """Último estado válido de la fuente/pista. No rejuvenece: la edad se calcula con el reloj actual."""
        now = self.clock.now_us()
        best = None
        for key, ts in self._tracks.items():
            if key[1] != source_id or ts.last_obs is None or (track_id is not None and key[3] != track_id):
                continue
            if best is None or ts.last_obs.t_origin_us >= best[1].last_obs.t_origin_us:
                best = (key, ts)
        if best is None or best[1].last_obs is None:
            return StateView(source_id, "none", "no_observations", now, None, None, None, None, "unknown")
        ts = best[1]
        lv = ts.last_valid
        if lv is None:
            return StateView(source_id, "degraded", f"last_status_{ts.last_obs.status}", now,
                             ts.last_obs.obs_id, None, None, None, ts.continuity)
        if not comparable(lv.clock, self.clock.domain):
            return StateView(source_id, "clock_incomparable", "clock_domain_mismatch", now, ts.last_obs.obs_id,
                             lv.obs_id, lv.t_origin_us, None, ts.continuity, lv)
        age = now - lv.t_origin_us
        if age > self.config.ttl_us:
            return StateView(source_id, "expired", "ttl_exceeded", now, ts.last_obs.obs_id, lv.obs_id,
                             lv.t_origin_us, age, ts.continuity, lv)
        if ts.last_obs.status != "ok":
            return StateView(source_id, "degraded", f"last_status_{ts.last_obs.status}", now, ts.last_obs.obs_id,
                             lv.obs_id, lv.t_origin_us, age, ts.continuity, lv)
        return StateView(source_id, "valid", "", now, ts.last_obs.obs_id, lv.obs_id, lv.t_origin_us, age,
                         ts.continuity, lv)

    # ------------------------------------------------------------------ ciclo de vida
    def run(self, source) -> dict:
        """Consume una fuente completa; libera recursos aunque falle."""
        try:
            for item in source:
                self.ingest(item)
            return self.close("end_of_stream")
        except BaseException as exc:
            self.close("error:" + type(exc).__name__, status="interrupted")
            raise
        finally:
            closer = getattr(source, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception as exc:  # noqa: BLE001
                    self._diag_entry("source_close_error", "source", repr(exc))

    def _summary_light(self) -> dict:
        return {"session_id": self.config.session_id, "closed": self.closed, "reason": self.close_reason}

    def summary(self) -> dict:
        cons = {r.consumer.name: {"active": r.active, "delivered": r.delivered, "events": r.events,
                                  "degraded_notices": r.degraded, "errors": r.errors,
                                  "retired_reason": r.retired_reason} for r in self._regs}
        d = {k: v for k, v in self.diag.items()}
        d["consumers"] = cons
        d["window_max_samples"] = self._arm.window_size() if self._arm else 0
        d["capabilities_active"] = list(self._caps)
        d["capabilities_unavailable"] = dict(self._unavailable)
        return d

    def close(self, reason: str = "closed", status: Optional[str] = None) -> dict:
        if self.closed:
            return self.summary()
        now = self.clock.now_us()
        try:
            if self._arm is not None:
                why = "stream_end" if reason in ("end_of_stream", "closed") else "session_error"
                self._emit(self._arm.finish(now, self.clock.domain, why))
        finally:
            self.closed, self.close_reason = True, reason
            for reg in self._regs:
                self._retire(reg, "session_closed")
            summ = self.summary()
            if self.writer:
                st = status or ("complete" if reason in ("end_of_stream", "closed") else "interrupted")
                self.writer.finalize(st, reason, summ, now)
        return summ
