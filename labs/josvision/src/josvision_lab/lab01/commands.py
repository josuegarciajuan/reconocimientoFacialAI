"""Comandos CLI de LAB01 (vídeo, humo, evaluación y reproducción sin proveedor)."""
from __future__ import annotations

import json
import os
import resource
import sys
import time

from josvision import (ArmConfig, RunReader, RunWriter, Session, SessionConfig,
                       VirtualClock)

from ..compare import compare_runs
from ..consumers import PaddleConsumer, StillnessConsumer
from ..providers.pose_onnx import COCO17, Frame, PoseProvider, ProviderForbiddenError
from ..providers.video_pose import VideoPoseSource
from ..report import write_report
from .evaluate import evaluate_take, load_profile


def _load_profile(path):
    return load_profile(path)


def _provider_from_profile(profile, model_path, *, backend=None):
    cfg = dict(profile.get("provider", {}))
    scene = dict(profile.get("scene", {}))
    return PoseProvider(
        model_path, config=cfg, backend=backend,
        input_size=cfg.get("input_size"),
        min_body_height=scene.get("min_body_height"),
        min_mean_q=scene.get("min_mean_q"),
        min_visible_q=cfg.get("min_visible_q"),
    )


def _profile_version(profile):
    return str(profile.get("version", "unknown"))


def cmd_provider_smoke(args) -> int:
    """Infiere un fotograma, mide cobertura de 17 puntos y tiempo; salida JSON."""
    profile = _load_profile(args.profile)
    if not os.path.isfile(args.image):
        print(json.dumps({"ok": False, "error": f"no existe la imagen {args.image}"}), file=sys.stderr)
        return 2
    import cv2  # perezoso
    img = cv2.imread(args.image)
    if img is None:
        print(json.dumps({"ok": False, "error": f"imagen ilegible {args.image}"}), file=sys.stderr)
        return 2
    h, w = img.shape[:2]
    try:
        prov = _provider_from_profile(profile, args.model)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}), file=sys.stderr)
        return 2
    t0 = time.perf_counter()
    est = prov.infer(Frame(image=img, size=(w, h)))
    dt_ms = (time.perf_counter() - t0) * 1000.0
    covered = sum(1 for j in est.joints.values() if j.visible and j.q >= 0.5)
    out = {
        "ok": True, "status": est.status, "reason": est.reason, "quality": est.quality,
        "calls": prov.calls, "inference_ms": round(dt_ms, 3),
        "coverage_q>=0.5": {"numerator": covered, "denominator": len(COCO17),
                            "ratio": round(covered / len(COCO17), 6)},
        "joints": {k: {"x": j.x, "y": j.y, "visible": j.visible, "q": j.q}
                   for k, j in est.joints.items()},
        "frame_size": [w, h], "profile_version": _profile_version(profile),
    }
    if getattr(args, "out_json", None):
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    if getattr(args, "review_image", None):
        try:
            from ..providers.video_pose import annotate_frame
            ann = annotate_frame(cv2, img, est.joints, 0, (w, h))
            os.makedirs(os.path.dirname(os.path.abspath(args.review_image)), exist_ok=True)
            cv2.imwrite(args.review_image, ann)
        except Exception as exc:  # noqa: BLE001
            out["review_image_error"] = repr(exc)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_video_extract(args) -> int:
    """Recorre un vídeo una vez, guarda ejecución JosVision y copia de revisión."""
    profile = _load_profile(args.profile)
    cfg = dict(profile.get("arm", {}))
    arm = ArmConfig(**cfg) if cfg else ArmConfig()
    try:
        provider = _provider_from_profile(profile, args.model)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}), file=sys.stderr)
        return 2
    every_n = int(args.every_n if args.every_n is not None
                  else profile.get("video", {}).get("every_n", 1))
    take = args.take_name or os.path.splitext(os.path.basename(args.video))[0]
    source = VideoPoseSource(
        args.video, provider, every_n=every_n, take_name=take,
        session_id=args.session_id, review_video=args.review_video,
        t_err_pts_us=int(profile.get("video", {}).get("pts_t_err_us", 1000)),
    )
    consumers = [PaddleConsumer("right", "paddle"), StillnessConsumer()]
    caps = ("observations", "arm.metrics", "arm.episodes")
    config = SessionConfig(session_id=args.session_id, profile="lab.arms", capabilities=caps,
                           ttl_us=300_000, arm=arm)
    clock = VirtualClock(source.clock)
    manifest = {
        "mode": "normal", "replay_of": None, "session_id": args.session_id,
        "profile": "lab.arms", "capabilities": list(caps), "config": config.to_dict(),
        "source": source.info(), "joint_schema": list(COCO17), "clock": source.clock,
        "calibration": {"status": "absent", "note": "sin calibración: solo coordenadas de imagen"},
        "provider": {"name": provider.PROVIDER_NAME, "version": _profile_version(profile)},
        "profile_lab01": {"version": profile.get("version"), "frozen": profile.get("frozen")},
        "results": {"consumers": "consumers/*.json", "diagnostics": "diagnostics.json",
                    "metrics": "metrics.json", "report": "report.html"},
    }
    writer = RunWriter(args.out, args.run_id, manifest)
    session = Session(config, clock, writer)
    for c in consumers:
        session.add_consumer(c)
    t0 = time.perf_counter()
    summary = session.run(source)
    wall = time.perf_counter() - t0
    for c in consumers:
        if hasattr(c, "result"):
            writer.write_aux(f"consumers/{c.name}.json", c.result())
    writer.write_aux("metrics.json", {"volatile": True, "timing": {"wall_s": wall},
                                      "stage_time_ns": session.diag["stage_time_ns"]})
    extraction = {
        "schema": "josvision.extraction/1", "take": take, "video": os.path.basename(args.video),
        "every_n": every_n, "selected_frames": source.selected_frames,
        "provider_calls": provider.calls, "source_inference_calls": source.inference_calls,
        "calls_per_selected_frame": (provider.calls / source.selected_frames) if source.selected_frames else None,
        "gaps": source.gaps, "pts_mode": source.pts_mode, "clock": source.clock,
        "profile_version": profile.get("version"),
    }
    writer.write_aux("extraction.json", extraction)
    run_dir = writer.dir
    report = write_report(run_dir, title=f"{take} (VÍDEO ANOTADO - LAB01)")
    print(json.dumps({"ok": True, "run_dir": run_dir, "report": report,
                      "selected_frames": source.selected_frames, "provider_calls": provider.calls,
                      "gaps": len(source.gaps), "admitted": summary["admitted"]}, ensure_ascii=False))
    return 0


def cmd_evaluate(args) -> int:
    profile = _load_profile(args.profile)
    with open(args.reference, encoding="utf-8") as fh:
        ref = json.load(fh)
    reader = RunReader(args.run_dir)
    events = list(reader.iter_events())
    out = evaluate_take(ref, events, profile=profile, take_id=args.take or os.path.basename(args.run_dir))
    out["run"] = {"run_dir": args.run_dir, "run_id": reader.manifest.get("run_id"),
                  "profile_version": profile.get("version")}
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_no_provider(args) -> int:
    """LAB01.5: reproduce sin proveedor, mide recursos y comprueba bloqueo del proveedor."""
    if os.environ.get("JOSVISION_FORBID_PROVIDER") != "1":
        os.environ["JOSVISION_FORBID_PROVIDER"] = "1"
    import importlib.util
    ort_installed = importlib.util.find_spec("onnxruntime") is not None
    from ..runner import replay_run
    t0 = time.perf_counter()
    res = replay_run(args.run_dir, args.out, args.run_id, with_report=args.report)
    wall_s = time.perf_counter() - t0
    ru = resource.getrusage(resource.RUSAGE_SELF)
    diffs = compare_runs(args.run_dir, res["run_dir"])
    blocked = False
    try:
        PoseProvider(backend=object())
    except ProviderForbiddenError:
        blocked = True
    reader = RunReader(args.run_dir)
    end_us = reader.manifest.get("end_us")
    minutes = (end_us / 60_000_000.0) if end_us else None
    out = {
        "schema": "josvision.lab01.no_provider/1",
        "run_dir": args.run_dir, "replay_dir": res["run_dir"],
        "provider_calls": 0, "provider_invocation_blocked": blocked,
        "onnxruntime_installed": ort_installed,
        "onnxruntime_imported": "onnxruntime" in sys.modules,
        "discrepancies": len(diffs), "differences": diffs[:20],
        "wall_s": round(wall_s, 4),
        "cpu_user_s": round(ru.ru_utime, 4), "cpu_sys_s": round(ru.ru_stime, 4),
        "max_rss_kb": int(ru.ru_maxrss),
        "video_minutes": None if minutes is None else round(minutes, 4),
        "cpu_user_s_per_minute": None if not minutes else round(ru.ru_utime / minutes, 4),
        "max_rss_kb_per_minute": None if not minutes else round(ru.ru_maxrss / minutes, 2),
    }
    if args.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not diffs and blocked else 1
