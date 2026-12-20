"""Ejecuta una sesión de laboratorio: sesión + escritor + consumidores + salidas + informe."""
from __future__ import annotations

import json
import os
import time
from typing import Iterable, Optional

from josvision import (ArmConfig, RunReader, RunReplaySource, Session, SessionConfig, VirtualClock,
                       summarize_gestures)

from .consumers import PaddleConsumer, StillnessConsumer
from .synthetic import CLOCK, ScenarioSpec, SyntheticArmSource

DEFAULT_ARM = ArmConfig()


def default_consumers():
    return [PaddleConsumer("right", "paddle"), StillnessConsumer()]


def consumers_for_names(names) -> list:
    """Reconstruye los consumidores declarados en un manifiesto (reproducción sin proveedor)."""
    out = []
    for n in names or []:
        if n == "live-hud":
            from .live.hud import LiveHudConsumer
            out.append(LiveHudConsumer("live-hud"))
        elif n == "paddle":
            from .lab02.pong import FilteredPaddleConsumer, make_filter
            out.append(FilteredPaddleConsumer(make_filter("direct"), side="right", name="paddle"))
        elif n == "stillness":
            out.append(StillnessConsumer())
        elif n.startswith("pong:"):
            from .lab02.pong import FilteredPaddleConsumer, make_filter
            parts = n.split(":")
            side = parts[1] if len(parts) > 1 else "right"
            filt = parts[2] if len(parts) > 2 else "ema"
            out.append(FilteredPaddleConsumer(make_filter(filt), side=side, name="paddle"))
        elif n.startswith("mailboxes:"):
            from .lab02.distribution import MailboxFanoutConsumer
            specs = [s for s in n.split(":", 1)[1].split(";") if s]
            out.append(MailboxFanoutConsumer(specs))
    return out


def capabilities_for(consumers: Iterable) -> tuple:
    caps = {"observations", "arm.episodes"}
    for c in consumers:
        caps.update(c.needs)
    return tuple(sorted(caps))


def make_session(session_id: str, consumers, writer=None, arm: ArmConfig = DEFAULT_ARM, ttl_us=300_000,
                 profile="lab.arms", capabilities=None):
    cfg = SessionConfig(session_id=session_id, profile=profile,
                        capabilities=tuple(capabilities) if capabilities is not None else capabilities_for(consumers),
                        ttl_us=ttl_us, arm=arm)
    return Session(cfg, VirtualClock(CLOCK), writer)


def _manifest(cfg: SessionConfig, source_info: dict, mode: str, replay_of: Optional[str] = None) -> dict:
    from josvision import JOINTS
    return {"mode": mode, "replay_of": replay_of, "session_id": cfg.session_id, "profile": cfg.profile,
            "capabilities": list(cfg.capabilities), "config": cfg.to_dict(), "source": source_info,
            "joint_schema": list(JOINTS), "clock": CLOCK,
            "calibration": {"status": "absent", "note": "sin calibración: solo coordenadas de imagen"},
            "provider": {"name": source_info.get("provider"), "version": source_info.get("provider_version")},
            "results": {"consumers": "consumers/*.json", "diagnostics": "diagnostics.json",
                        "metrics": "metrics.json", "report": "report.html"}}


def write_outputs(writer, session: Session, consumers, timing: dict) -> None:
    for c in consumers:
        if not hasattr(c, "result"):
            continue
        writer.write_aux(f"consumers/{c.name}.json", c.result())
    writer.write_aux("metrics.json", {"volatile": True, "timing": timing,
                                      "stage_time_ns": session.diag["stage_time_ns"]})


def run_scenario(spec: ScenarioSpec, out_root: str, run_id: str, consumers=None, arm: ArmConfig = DEFAULT_ARM,
                 ttl_us: int = 300_000, with_report: bool = True, extra_sources=None):
    from josvision import RunWriter
    from .report import write_report
    consumers = consumers if consumers is not None else default_consumers()
    source = SyntheticArmSource(spec)
    probe = make_session(spec.session_id, consumers, arm=arm, ttl_us=ttl_us)
    writer = RunWriter(out_root, run_id, _manifest(probe.config, source.info(), "normal"))
    session = make_session(spec.session_id, consumers, writer, arm=arm, ttl_us=ttl_us)
    results = [session.add_consumer(c) for c in consumers]
    t0 = time.perf_counter()
    summary = session.run(source)
    elapsed = time.perf_counter() - t0
    write_outputs(writer, session, consumers, {"wall_s": elapsed})
    run_dir = writer.dir
    if with_report:
        write_report(run_dir, title=f"{spec.name} (DATOS SINTÉTICOS)")
    return {"run_dir": run_dir, "session": session, "source": source, "summary": summary,
            "consumers": consumers, "add_results": results}


def replay_run(run_dir: str, out_root: str, run_id: str, consumers=None, with_report: bool = True,
               ttl_us: Optional[int] = None):
    """Reproduce desde disco (otro proceso, sin proveedor). Reconstruye eventos y salidas de consumidores."""
    from josvision import RunWriter
    from .report import write_report
    reader = RunReader(run_dir)
    m = reader.manifest
    cfg_d = m["config"]
    arm = ArmConfig(**cfg_d["arm"])
    if consumers is None:
        names = m.get("consumer_names")
        consumers = consumers_for_names(names) if names is not None else default_consumers()
    source = RunReplaySource(run_dir)
    cfg = SessionConfig(session_id=cfg_d["session_id"], profile=cfg_d["profile"],
                        capabilities=tuple(cfg_d["capabilities"]), ttl_us=ttl_us or cfg_d["ttl_us"], arm=arm)
    writer = RunWriter(out_root, run_id, _manifest(cfg, m["source"], "replay", m["run_id"]))
    # El dominio de reloj debe coincidir con el de las muestras guardadas (p. ej. mono:live).
    clock_domain = m.get("clock") or CLOCK
    session = Session(cfg, VirtualClock(clock_domain), writer)
    for c in consumers:
        session.add_consumer(c)
    t0 = time.perf_counter()
    summary = session.run(source)
    write_outputs(writer, session, consumers, {"wall_s": time.perf_counter() - t0})
    if with_report:
        write_report(writer.dir, title=f"reproducción de {m['run_id']} (DATOS SINTÉTICOS)")
    return {"run_dir": writer.dir, "session": session, "summary": summary, "consumers": consumers}


def gestures_of(run_dir: str) -> list:
    return summarize_gestures(list(RunReader(run_dir).iter_events()))
