"""Comando ``josvision_lab lab02-synthetic``: ejecuta las demostraciones SINTÉTICAS de LAB02.

No toca cámara real, vídeo real, datos de personas ni el núcleo. Sirve para repetir en un
venv limpio las pruebas de software de LAB02.1–LAB02.4 y obtener un resumen JSON sin imágenes.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Optional

from josvision import JOINTS, Joint, Observation, Session, SessionConfig, VirtualClock

from ..providers.pose_onnx import PoseEstimate
from .distribution import DROP_OLDEST, NO_SILENT_LOSS, SharedInferenceDistributor
from .filters import (DirectFilter, EmaFilter, OneEuroFilter, ema_alpha_for_cutoff,
                      ema_step_delay_us, step_response)
from .latency import analyze_latency
from .live_camera import CLOCK_DOMAIN_LIVE, CameraEvent, LiveCameraSource, ScriptedCamera, estimate_capture_delay

PERIOD_US = 33_333


class _CountingPose:
    """Postura sintética inyectada: 17 puntos conocidos y contador de inferencias."""

    def __init__(self, status: str = "ok"):
        self.calls = 0
        self.status = status

    def __call__(self, payload, size):
        self.calls += 1
        joints = {}
        if self.status != "no_subject":
            for i, name in enumerate(JOINTS):
                joints[name] = Joint(round(0.2 + (i % 5) * 0.1, 6), round(0.1 + (i // 5) * 0.1, 6), True, 0.9)
        st = "no_subject" if self.status == "no_subject" else self.status
        return PoseEstimate(joints if st != "no_subject" else {}, 0.9, st, "" if st == "ok" else st, calls=self.calls)


def _check_obs(obs: Observation) -> Observation:
    return Observation.from_dict(obs.to_dict())


def run_live_camera_demo() -> dict:
    """10 fotogramas + congelación + reconexión + silencio -> Observation live y Tick."""
    t0 = 1_000_000
    delay_us = 50_000
    events = []
    for i in range(10):
        payload = b"frame-%d" % i
        if i == 4:
            payload = b"frame-3"          # fotograma repetido => congelación
        conn = 0 if i < 7 else 1          # reconexión en el 7
        events.append(CameraEvent(t0 + i * PERIOD_US, payload, (1280, 720), conn))
    events.append(CameraEvent(t0 + 9 * PERIOD_US + 400_000, None, (1280, 720), 1))  # silencio > TTL
    pose = _CountingPose()
    src = LiveCameraSource(ScriptedCamera(events), pose, source_id="live-syn-0", session_id="lab02",
                           delay_us=delay_us, delay_err_us=2_000)
    cfg = SessionConfig(session_id="lab02", profile="lab.minimal", capabilities=("observations",),
                        ttl_us=300_000)
    session = Session(cfg, VirtualClock(CLOCK_DOMAIN_LIVE))
    summary = session.run(src)
    # validación contractual de lo emitido: re-ingerir las observaciones generadas por la fuente
    valid = 0
    src2 = LiveCameraSource(ScriptedCamera(events), _CountingPose(), source_id="live-syn-0",
                            session_id="lab02", delay_us=delay_us, delay_err_us=2_000)
    for item in src2:
        if isinstance(item, Observation):
            _check_obs(item)
            valid += 1
    return {
        "frames_read": src.frames_read,
        "frames_emitted": src.frames_emitted,
        "frozen_frames": src.frozen_frames,
        "reconnections": src.reconnections,
        "silent_ticks": src.silent_ticks,
        "inference_calls": src.inference_calls,
        "pose_fn_calls": pose.calls,
        "delay_us": delay_us,
        "t_err_us": 2_000,
        "admitted": summary["admitted"],
        "degradations": summary["degradations"],
        "contract_valid_observations": valid,
        "clock": CLOCK_DOMAIN_LIVE,
        "origin": "live",
    }


def run_delay_calibration_demo() -> dict:
    """30 destellos sintéticos con retraso conocido 42 000 µs y dispersión +-1 500 µs."""
    pairs = []
    base_retardo = 42_000
    jitter = [0, 500, -500, 1000, -1000, 1500, -1500, 250, -250, 750, -750, 0, 800, -800, 1200, -1200,
              300, -300, 900, -900, 100, -100, 600, -600, 1400, -1400, 400, -400, 1100, -1100]
    for i, j in enumerate(jitter):
        t_event = 1_000_000 + i * 100_000
        pairs.append((t_event, t_event + base_retardo + j))
    return estimate_capture_delay(pairs)


def _synthetic_obs(i: int) -> Observation:
    joints = {name: {"x": 0.5, "y": 0.3 + 0.01 * (i % 5), "visible": True, "q": 0.9} for name in JOINTS}
    return Observation(
        obs_id=f"syn:{i}", seq=i, session_id="lab02", source_id="syn", generation=0, track_id="t0",
        kind="body.pose2d", origin="synthetic", nature="observed", t_origin_us=i * PERIOD_US,
        clock="virtual:main", t_err_us=0, frame="image_norm", frame_size=(1280, 720),
        data={"joints": joints}, status="ok", quality=0.9,
        t_recv_us=i * PERIOD_US, recv_clock="virtual:main",
    )


def run_distribution_demo() -> dict:
    dist = SharedInferenceDistributor(model="injected", config="cfg-1", scope="lab02")
    dist.add_consumer("fast", capacity=4, policy=DROP_OLDEST)
    dist.add_consumer("slow", capacity=2, policy=DROP_OLDEST)
    dist.add_consumer("episodes", capacity=2, policy=DROP_OLDEST)
    for i in range(10):
        dist.process_frame(
            source_id="syn", generation=0, frame_key=f"f{i}",
            pose_fn=lambda i=i: _synthetic_obs(i),
            event=(f"ep{i}" if i % 3 == 0 else None),
        )
    # el consumidor rápido drena en cada paso (aquí solo al final para mostrar la cola acotada)
    slow_before = dist.mailboxes["slow"].max_age_us(10 * PERIOD_US)
    dist.mailboxes["fast"].drain()
    kept = dist.mailboxes["slow"].drain()
    eps = dist.mailboxes["episodes"].drain_episodes()
    summary = dist.summary()
    # aislamiento: otro distribuidor con la misma clave NO comparte la inferencia
    other = SharedInferenceDistributor(model="injected", config="cfg-1", scope="lab02")
    other.add_consumer("solo", capacity=1)
    other_calls = {"n": 0}

    def pose2():
        other_calls["n"] += 1
        return _synthetic_obs(0)

    other.process_frame(source_id="syn", generation=0, frame_key="f0", pose_fn=pose2)
    return {
        "summary": summary,
        "slow_max_age_us": slow_before,
        "slow_retained": [o.obs_id for o in kept],
        "episodes_delivered": len(eps),
        "isolated_instance_inferences": other_calls["n"],
        "isolated_shares_with_first": other.summary()["shared_hits"] > 0,
    }


def run_filters_demo() -> dict:
    n = 60
    times = [i * PERIOD_US for i in range(n)]
    step_t = 10 * PERIOD_US
    values = [0.0 if t < step_t else 1.0 for t in times]
    alpha = 0.2
    cutoff = 2.0
    alpha_cut = ema_alpha_for_cutoff(cutoff, PERIOD_US)
    out = {}
    for name, filt in (
        ("direct", DirectFilter()),
        ("ema", EmaFilter(alpha)),
        ("one_euro_beta0", OneEuroFilter(min_cutoff=cutoff, beta=0.0)),
    ):
        r = step_response(times, values, filt, step_t, 1.0, 0.5)
        out[name] = {"delay_us": r["delay_us"], "crossed": r["crossed"]}
    out["ema_analytic_delay_us"] = ema_step_delay_us(alpha, PERIOD_US, 0.5)
    out["one_euro_beta0_analytic_delay_us"] = ema_step_delay_us(alpha_cut, PERIOD_US, 0.5)
    out["period_us"] = PERIOD_US
    out["alpha_ema"] = alpha
    out["one_euro_beta0_alpha_equivalent"] = round(alpha_cut, 9)
    return out


def run_latency_demo() -> dict:
    """100 eventos sintéticos con latencia base 45 ms y deriva creciente conocida."""
    pairs = []
    base_us = 45_000
    for i in range(100):
        t_phys = 1_000_000 + i * 120_000
        lat = base_us + (i % 5) * 2_000 + i * 50      # deriva +50 µs por evento
        pairs.append((t_phys, t_phys + lat))
    res = analyze_latency(pairs, expected_events=100)
    return res


def collect() -> dict:
    return {
        "schema": "josvision.lab02.synthetic/1",
        "nivel_evidencia": "demostracion_sintetica",
        "live_camera": run_live_camera_demo(),
        "delay_calibration": run_delay_calibration_demo(),
        "distribution": run_distribution_demo(),
        "filters": run_filters_demo(),
        "latency_analysis": run_latency_demo(),
    }


def cmd_lab02_synthetic(args) -> int:
    out = collect()
    if getattr(args, "out_json", None):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _write_json(path, out):
    if path:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)


def cmd_lab02_flash(args) -> int:
    """LAB02.1: calibración de retraso con destellos (pares directos o traza de brillo)."""
    from .live_camera import estimate_capture_delay
    from ..live.flash import calibrate_flash_delay, detect_flash_frames, pair_flash_events
    if args.pairs_json:
        with open(args.pairs_json, encoding="utf-8") as fh:
            raw = json.load(fh)
        pairs = raw.get("pairs", raw) if isinstance(raw, dict) else raw
        out = {"schema": "josvision.lab02.flash/1", "source": "pairs"}
        out.update(calibrate_flash_delay(pairs))
    elif args.trace_json:
        with open(args.trace_json, encoding="utf-8") as fh:
            tr = json.load(fh)
        flashes = detect_flash_frames(tr["times_us"], tr["brightness"], threshold=args.threshold)
        pairing = pair_flash_events(tr.get("event_times_us", []), flashes,
                                    search_window_us=args.search_window_us)
        out = {"schema": "josvision.lab02.flash/1", "source": "trace",
               "detected_flashes": flashes, "pairing": pairing}
        out.update(calibrate_flash_delay(pairing["pairs"]))
    else:
        print(json.dumps({"ok": False, "error": "indica --pairs-json o --trace-json"}))
        return 2
    _write_json(getattr(args, "out_json", None), out)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_lab02_latency(args) -> int:
    """LAB02.4: análisis determinista de latencia física→pantalla."""
    from .latency import analyze_latency, analyze_trace
    if args.pairs_json:
        with open(args.pairs_json, encoding="utf-8") as fh:
            raw = json.load(fh)
        pairs = raw.get("pairs", raw) if isinstance(raw, dict) else raw
        out = analyze_latency(pairs, expected_events=args.expected_events)
        out["schema"] = "josvision.lab02.latency/1"
        out["source"] = "pairs"
    elif args.trace_json:
        with open(args.trace_json, encoding="utf-8") as fh:
            tr = json.load(fh)
        out = analyze_trace(tr["times_us"], tr["physical"], tr["screen"],
                            threshold=args.threshold, expected_events=args.expected_events,
                            max_latency_us=args.max_latency_us)
        out["schema"] = "josvision.lab02.latency/1"
        out["source"] = "trace"
    else:
        print(json.dumps({"ok": False, "error": "indica --pairs-json o --trace-json"}))
        return 2
    _write_json(getattr(args, "out_json", None), out)
    print(json.dumps(out, ensure_ascii=False))
    return 0
