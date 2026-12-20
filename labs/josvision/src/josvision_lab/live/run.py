"""M1 · ``live-run``: cámara + proveedor inyectable + LiveCameraSource + Session + HUD.

Flujo (sin tocar ``packages/josvision`` ni importar ``motor``):

    OpenCVCamera (o ScriptedCamera sintética) -> LiveCameraSource -> Session(arm.episodes)
        -> LiveHudConsumer (HUD HTML en 127.0.0.1 o ventana OpenCV) + RunWriter

* Con proveedor real RTMPose: se pasa ``--model <pesos.onnx> --profile <lab01.json>``.
  El backend ONNX usa ``intra_op_num_threads <= 2`` y la ejecución debe lanzarse con
  ``nice -n 19`` (el CLI no lo impone; se documenta en la guía).
* Sin puerta 1 (pesos no aprobados): ``--synthetic`` usa una cámara y postura sintéticas
  (mismo camino ``LiveCameraSource`` + ``Session``) y escribe la ejecución reproducible.
* El registro (``RunWriter``) permite reproducir sin proveedor con
  ``josvision_lab replay`` (reloj y fuente se toman del manifiesto).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from josvision import (JOINTS, ArmConfig, Joint, RunWriter, Session, SessionConfig, VirtualClock)

from ..providers.pose_onnx import Frame, PoseEstimate
from .hud import (HtmlHudServer, LiveHudConsumer, format_lines, render_overlay,
                  write_static_hud)

CLOCK_DOMAIN_LIVE = "mono:live"


@dataclass
class LiveRunConfig:
    out: str
    run_id: str
    synthetic: bool = False
    camera: str = "0"
    model: Optional[str] = None
    profile: Optional[str] = None
    hud: str = "html"                      # html | window | none
    hud_port: int = 8765
    hud_out: Optional[str] = None          # HTML estático (modo sintético o html sin servidor)
    serve_html: bool = True                # en modo real con hud=html: servidor local 127.0.0.1
    duration_s: Optional[float] = None
    max_frames: Optional[int] = None
    delay_us: int = 0
    delay_err_us: int = 0
    session_id: str = "lab02-live"
    source_id: str = "live-cam-0"
    track_id: str = "t0"
    ttl_us: int = 300_000
    fps: float = 30.0
    intra_op_threads: int = 2
    report: bool = True
    hud_every_n: int = 1
    quiet: bool = False
    pong: bool = False
    pong_side: str = "right"
    filter: str = "ema"
    mailbox_specs: list = field(default_factory=list)   # M2: ["nombre:capacidad[:politica]"]
    flash_pairs_json: Optional[str] = None              # M2: pares (evento, fotograma) µs


def load_profile(path: Optional[str]) -> dict:
    if not path:
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def build_pose_provider(model_path: str, profile: dict, *, intra_op_threads: int = 2):
    """Proveedor RTMPose ONNX real (importa onnxruntime solo al construirlo)."""
    from ..providers.pose_onnx import PoseProvider
    cfg = dict(profile.get("provider", {}))
    cfg["intra_op_num_threads"] = max(1, min(2, int(intra_op_threads)))
    scene = profile.get("scene", {})
    return PoseProvider(
        model_path, config=cfg, input_size=cfg.get("input_size"),
        min_body_height=scene.get("min_body_height"),
        min_mean_q=scene.get("min_mean_q"),
        min_visible_q=cfg.get("min_visible_q"),
    )


def synthetic_live_scenario():
    """Secuencia sintética para live-run: derecha, izquierda, ambos, bajo hombro y vacío."""
    from ..synthetic import ScenarioSpec, Seg
    return ScenarioSpec(
        name="LIVE-SYN", duration_ms=15_500, rate_hz=30.0, frame_size=(640, 480),
        source_id="live-syn-0", session_id="lab02-live", track_id="t0",
        segs=(
            Seg("right", 1000, 4000),                     # derecha arriba
            Seg("left", 5000, 8000),                      # izquierda arriba
            Seg("left", 9000, 12000),                     # ambas arriba a la vez
            Seg("right", 9000, 12000),
            Seg("right", 13000, 14000, level=0.55, amp=0.10, period_ms=400),  # bajo el hombro
        ),
        hidden=(("left_wrist", 9500, 9750),),
        no_subject=((14500, 15600),),
    )


class _SyntheticPoseFn:
    """Traduce la postura sintética del escenario a ``PoseEstimate`` (mismo contrato que RTMPose)."""

    def __init__(self, observations):
        self._obs = list(observations)
        self._i = 0
        self.calls = 0

    @property
    def name(self):
        return "synthetic-live"

    def __call__(self, payload, size):
        if self._i >= len(self._obs):
            return PoseEstimate({}, 0.0, "no_subject", "no_subject", calls=self.calls)
        obs = self._obs[self._i]
        self._i += 1
        self.calls += 1
        if obs.status == "no_subject":
            return PoseEstimate({}, 0.0, "no_subject", "no_subject", calls=self.calls)
        joints = {n: Joint(j.x, j.y, j.visible, j.q) for n, j in obs.joints().items()}
        return PoseEstimate(joints, float(obs.quality or 0.0), obs.status, "", calls=self.calls)


def synthetic_live_inputs(scenario=None):
    """Devuelve ``(camera, pose_fn, provider_info)`` sintéticos con reloj de eventos."""
    from ..synthetic import SyntheticArmSource
    from ..lab02.live_camera import CameraEvent, ScriptedCamera
    spec = scenario or synthetic_live_scenario()
    obs = list(SyntheticArmSource(spec))
    events = [CameraEvent(t_us=o.t_origin_us, payload=b"syn-" + o.obs_id.encode(),
                          size=tuple(o.frame_size), connection=o.generation) for o in obs]
    pose = _SyntheticPoseFn(obs)
    info = {"provider": pose.name, "provider_version": "1", "scenario": spec.name,
            "scenario_hash": spec.spec_hash(), "synthetic": True}
    return ScriptedCamera(events), pose, info


class _BoundedCamera:
    """Envuelve una cámara real para detenerla por frames o duración (sin cambiar su semántica)."""

    def __init__(self, camera, max_frames: Optional[int] = None, max_duration_s: Optional[float] = None):
        self.camera = camera
        self.max_frames = max_frames
        self.max_duration_s = max_duration_s

    def __iter__(self):
        t0 = time.monotonic()
        n = 0
        for ev in self.camera:
            if self.max_frames is not None and n >= self.max_frames:
                break
            if self.max_duration_s is not None and (time.monotonic() - t0) >= self.max_duration_s:
                break
            n += 1
            yield ev

    def close(self):
        closer = getattr(self.camera, "close", None)
        if callable(closer):
            closer()


def _opencv_camera(device):
    from ..lab02.live_camera import OpenCVCamera
    dev = device
    if isinstance(device, str) and device.isdigit():
        dev = int(device)
    return OpenCVCamera(dev)


def _ev_camera(events):  # pragma: no cover - utilidad para dobles en pruebas
    from ..lab02.live_camera import ScriptedCamera
    return ScriptedCamera(events)


class _StopFlag:
    def __init__(self):
        self.stop = False
        self.reason = ""


def _effective_fps(source) -> Optional[float]:
    n = getattr(source, "frames_emitted", 0)
    t0 = getattr(source, "_first_t_recv_us", None)
    t1 = getattr(source, "_last_t_recv_us", None)
    if n and n > 1 and t0 is not None and t1 is not None and t1 > t0:
        return (n - 1) / ((t1 - t0) / 1_000_000.0)
    return None


def run_live(config: LiveRunConfig) -> dict:
    profile = {}
    if config.profile:
        if os.path.isfile(config.profile):
            profile = load_profile(config.profile)
        elif not config.synthetic:
            raise FileNotFoundError(f"no existe el perfil: {config.profile}")
    flash_calibration = None
    delay_us, delay_err_us = config.delay_us, config.delay_err_us
    if config.flash_pairs_json:
        from .flash import calibrate_flash_delay
        with open(config.flash_pairs_json, encoding="utf-8") as fh:
            raw = json.load(fh)
        pairs = raw.get("pairs", raw) if isinstance(raw, dict) else raw
        flash_calibration = calibrate_flash_delay(pairs)
        if flash_calibration.get("usable"):
            delay_us = int(flash_calibration["median_us"])
            delay_err_us = int(flash_calibration["t_err_us"])
    arm_cfg = ArmConfig(**profile["arm"]) if profile.get("arm") else ArmConfig()
    caps = ("observations", "arm.metrics", "arm.episodes")
    if config.synthetic:
        camera, pose_fn, provider_info = synthetic_live_inputs()
        source_id = config.source_id if config.source_id != "live-cam-0" else "live-syn-0"
    else:
        if not config.model:
            from ..providers.pose_onnx import ModelUnavailableError
            raise ModelUnavailableError("falta --model <pesos.onnx> (puerta 1 pendiente: usa --synthetic)")
        provider = build_pose_provider(config.model, profile, intra_op_threads=config.intra_op_threads)
        camera = _BoundedCamera(_opencv_camera(config.camera), config.max_frames, config.duration_s)
        source_id = config.source_id
        raw_pose = provider.infer

        def pose_fn(payload, size):
            return raw_pose(Frame(image=payload, size=tuple(size)))

        provider_info = {"provider": provider.PROVIDER_NAME,
                         "provider_version": str(profile.get("version", "unknown"))}

    from ..lab02.live_camera import LiveCameraSource
    source = LiveCameraSource(
        camera, pose_fn, source_id=source_id, session_id=config.session_id,
        clock_domain=CLOCK_DOMAIN_LIVE, delay_us=delay_us,
        delay_err_us=delay_err_us, track_id=config.track_id,
        provider_name=provider_info.get("provider", "injected-pose"),
        provider_version=provider_info.get("provider_version", "1"),
    )
    cfg = SessionConfig(session_id=config.session_id, profile="lab.arms", capabilities=caps,
                        ttl_us=config.ttl_us, arm=arm_cfg)
    clock = VirtualClock(CLOCK_DOMAIN_LIVE)
    manifest = {
        "mode": "live-run-synthetic" if config.synthetic else "live-run",
        "replay_of": None, "session_id": config.session_id, "profile": "lab.arms",
        "capabilities": list(caps), "config": cfg.to_dict(), "source": source.info(),
        "joint_schema": list(JOINTS), "clock": CLOCK_DOMAIN_LIVE,
        "calibration": ({"status": "flash_calibrated", "delay_us": delay_us,
                         "delay_err_us": delay_err_us, "flash": flash_calibration}
                        if flash_calibration is not None else
                        ({"status": "declared", "delay_us": delay_us,
                          "delay_err_us": delay_err_us,
                          "note": "retraso declarado manualmente; calibrar con destello (lab02-flash)"}
                         if delay_us or delay_err_us else {"status": "absent"})),
        "provider": provider_info,
        "synthetic": bool(config.synthetic),
        "consumer_names": [],   # se rellena tras crear los consumidores
        "results": {"consumers": "consumers/*.json", "diagnostics": "diagnostics.json",
                    "metrics.json": "metrics.json", "live_hud": "live-hud.html"},
    }
    pong_consumer = None
    mailboxes = None
    consumer_names = []
    if config.pong:
        from ..lab02.pong import FilteredPaddleConsumer, make_filter
        pong_consumer = FilteredPaddleConsumer(make_filter(config.filter), side=config.pong_side,
                                               name="paddle")
        consumer_names.append(f"pong:{config.pong_side}:{config.filter}")
    if config.mailbox_specs:
        from ..lab02.distribution import MailboxFanoutConsumer
        mailboxes = MailboxFanoutConsumer(config.mailbox_specs)
        consumer_names.append("mailboxes:" + ";".join(config.mailbox_specs))
    hud_consumer = LiveHudConsumer("live-hud", ttl_us=config.ttl_us, pong=pong_consumer)
    consumer_names.append("live-hud")
    manifest["consumer_names"] = consumer_names

    writer = RunWriter(config.out, config.run_id, manifest)
    session = Session(cfg, clock, writer)
    consumers = ([pong_consumer] if pong_consumer is not None else []) + \
                ([mailboxes] if mailboxes is not None else []) + [hud_consumer]
    for c in consumers:
        session.add_consumer(c)

    server = None
    snapshots = []
    stop = _StopFlag()
    snap_every = max(1, int(config.hud_every_n))
    frame_idx = 0
    window_mode = (config.hud == "window") and not config.synthetic
    latest_image = {"img": None}
    if window_mode:
        class _CapturedPose:
            def __call__(self, payload, size):
                latest_image["img"] = payload
                return pose_fn(payload, size)
        source.pose_fn = _CapturedPose()

    if not config.synthetic and config.hud == "html" and config.serve_html:
        server = HtmlHudServer(port=config.hud_port)
    t_start = time.monotonic()
    close_reason = "end_of_stream"
    try:
        for item in source:
            session.ingest(item)
            frame_idx += 1
            if frame_idx % snap_every == 0:
                snap = hud_consumer.snapshot(clock.now_us(), source=source,
                                             fps=_effective_fps(source), mailboxes=mailboxes)
                snapshots.append(snap)
                if server is not None:
                    server.update(snap)
                if window_mode and latest_image["img"] is not None:
                    import cv2
                    ann = render_overlay(cv2, latest_image["img"], snap)
                    cv2.imshow("JosVision live-run", ann)
                    key = cv2.waitKey(1) & 0xFF
                    if key in (ord("q"), 27):
                        stop.stop, stop.reason = True, "user_quit"
                        break
                if not config.quiet and config.synthetic is False and frame_idx % 30 == 0:
                    print(" | ".join(format_lines(snap)[:4]), flush=True)
            if config.max_frames is not None and frame_idx >= config.max_frames:
                close_reason = "end_of_stream"
                break
            if config.duration_s is not None and (time.monotonic() - t_start) >= config.duration_s:
                close_reason = "end_of_stream"
                break
    except KeyboardInterrupt:
        close_reason = "user_interrupt"
        stop.reason = "user_interrupt"
    finally:
        if window_mode:
            try:
                import cv2
                cv2.destroyAllWindows()
            except Exception:  # noqa: BLE001
                pass
        summary = session.close(close_reason)
        if server is not None:
            server.close()
        # últimos auxiliares
        for c in consumers:
            if hasattr(c, "result"):
                writer.write_aux(f"consumers/{c.name}.json", c.result())
        wall = time.monotonic() - t_start
        writer.write_aux("metrics.json", {"volatile": True, "timing": {"wall_s": wall},
                                          "stage_time_ns": session.diag["stage_time_ns"]})
        result = {
            "ok": True, "run_dir": writer.dir, "mode": manifest["mode"],
            "synthetic": bool(config.synthetic), "samples": source.frames_emitted,
            "admitted": summary.get("admitted"), "events": summary.get("events_emitted"),
            "frames_emitted": source.frames_emitted, "inference_calls": source.inference_calls,
            "frozen_frames": source.frozen_frames, "reconnections": source.reconnections,
            "effective_fps": None if _effective_fps(source) is None else round(_effective_fps(source), 2),
            "delay_us": delay_us, "delay_err_us": delay_err_us,
            "flash_calibration": flash_calibration,
            "calls_per_emitted_frame": (
                round(source.inference_calls / source.frames_emitted, 6)
                if source.frames_emitted else None),
            "hud": config.hud, "hud_url": server.url if server is not None else None,
            "consumers": summary.get("consumers", {}),
            "mailboxes": mailboxes.summary() if mailboxes is not None else None,
        }
        if snapshots:
            hud_path = config.hud_out or os.path.join(writer.dir, "live-hud.html")
            if config.synthetic or server is None:
                write_static_hud(hud_path, snapshots, summary=result,
                                 title="live-run" + (" (SINTÉTICO)" if config.synthetic else ""))
            result["hud_html"] = hud_path
        if config.report:
            try:
                from ..report import write_report
                result["report"] = write_report(
                    writer.dir, title=("live-run SINTÉTICO" if config.synthetic else "live-run"))
            except Exception as exc:  # noqa: BLE001
                result["report_error"] = repr(exc)
        return result


def cmd_live_run(args) -> int:
    cfg = LiveRunConfig(
        out=args.out, run_id=args.run_id, synthetic=bool(args.synthetic),
        camera=args.camera, model=args.model, profile=args.profile,
        hud=args.hud, hud_port=args.hud_port, hud_out=args.hud_out,
        serve_html=not args.no_serve_html,
        duration_s=args.duration_s, max_frames=args.max_frames,
        delay_us=args.delay_us, delay_err_us=args.delay_err_us,
        session_id=args.session_id, source_id=args.source_id, track_id=args.track_id,
        ttl_us=args.ttl_us, fps=args.fps, intra_op_threads=args.intra_op_threads,
        report=not args.no_report, hud_every_n=args.hud_every_n, quiet=args.quiet,
        pong=args.pong, pong_side=args.pong_side, filter=args.filter,
        mailbox_specs=list(args.mailbox or []), flash_pairs_json=args.flash_pairs_json,
    )
    try:
        res = run_live(cfg)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(res, ensure_ascii=False))
    return 0
