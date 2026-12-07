"""CLI de la campaña de recall.

    python -m tools.campania record     # en producción: graba segmentos
    python -m tools.campania stop       # pide parada ordenada
    python -m tools.campania status     # estado del grabador y del puller
    python -m tools.campania pull       # en dev: trae segmentos + BD
    python -m tools.campania oracle     # en dev: analiza segmentos → pases
    python -m tools.campania report     # en dev: cruza y pinta el informe
    python -m tools.campania doctor     # diagnóstico de disco/anillo
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .config import load_config, load_cameras
from .segments import dir_size_bytes, list_segments, segment_coverage


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_record(args) -> int:
    from .recorder import run_recorder
    cfg = load_config(args.root)
    cams = None
    if args.cameras:
        cfg.cameras = args.cameras
        cams = load_cameras(cfg)
    return run_recorder(cfg, cams)


def cmd_stop(args) -> int:
    cfg = load_config(args.root)
    os.makedirs(cfg.spool_dir, exist_ok=True)
    with open(cfg.stop_file, "w", encoding="utf-8") as fh:
        fh.write("stop\n")
    print(f"[campania] STOP creado en {cfg.stop_file}")
    return 0


def cmd_status(args) -> int:
    from .puller import dev_state_file, free_gb, ring_dir
    cfg = load_config(args.root)
    out: dict = {"spool_dir": cfg.spool_dir, "ring_dir": ring_dir(cfg)}
    if os.path.isfile(cfg.state_file):
        try:
            with open(cfg.state_file, encoding="utf-8") as fh:
                out["recorder"] = json.load(fh)
        except (OSError, json.JSONDecodeError):
            out["recorder"] = None
    else:
        out["recorder"] = None
    if os.path.isfile(dev_state_file(cfg)):
        try:
            with open(dev_state_file(cfg), encoding="utf-8") as fh:
                out["puller"] = json.load(fh)
        except (OSError, json.JSONDecodeError):
            out["puller"] = None
    else:
        out["puller"] = None
    out["spool_bytes"] = dir_size_bytes(cfg.spool_dir)
    out["ring_bytes"] = dir_size_bytes(ring_dir(cfg))
    out["free_gb"] = round(free_gb(ring_dir(cfg)), 1)
    out["stop_requested"] = os.path.exists(cfg.stop_file)
    if args.json:
        _print_json(out)
        return 0
    rec = out.get("recorder") or {}
    print(f"grabador: {'activo' if rec else 'sin estado'}  "
          f"camaras={len(rec.get('cameras') or [])}  "
          f"fps={rec.get('fps_target')}  elapsed={rec.get('elapsed_s')}")
    for c in rec.get("cameras") or []:
        print(f"  cam {c.get('camera_id'):>3} {c.get('state'):<14} "
              f"{c.get('source','') or '-':<9} frames={c.get('frames_total')} "
              f"fps15={c.get('fps_15s')} seg={c.get('segments_total')} "
              f"err={c.get('last_error') or '-'}")
    pull = out.get("puller") or {}
    print(f"puller: ok={pull.get('ok')} free_gb={out['free_gb']} "
          f"ring={out['ring_bytes']}B spool={out['spool_bytes']}B "
          f"stop={'sí' if out['stop_requested'] else 'no'}")
    return 0


def cmd_pull(args) -> int:
    from .puller import export_db, pull_once
    cfg = load_config(args.root)
    if args.db_only:
        res = export_db(cfg)
    else:
        res = pull_once(cfg, db=not args.no_db)
    _print_json(res)
    return 0 if res.get("ok") else 1


def cmd_oracle(args) -> int:
    from .oracle import build, pases
    cfg = load_config(args.root)
    res = build(cfg, force=args.force, max_segments=args.max_segments,
                camera=args.cam)
    doc = pases(cfg, camera=args.cam)
    _print_json({
        "build": res,
        "cameras": {cam: {"pases_total": d["pases_total"],
                          "pases_usables": d["pases_usables"]}
                    for cam, d in (doc.get("cameras") or {}).items()},
    })
    return 0


def cmd_report(args) -> int:
    from .correlate import evaluate
    from .report import render
    cfg = load_config(args.root)
    informe = evaluate(cfg)
    if args.json:
        _print_json(informe)
    else:
        print(render(informe))
    return 0 if informe.get("ok") else 1


def cmd_doctor(args) -> int:
    from .puller import free_gb, ring_dir
    cfg = load_config(args.root)
    ring = ring_dir(cfg)
    segs = list_segments(ring)
    cov = segment_coverage(segs)
    out = {
        "root": cfg.root,
        "data_dir": cfg.data_dir,
        "ring_dir": ring,
        "free_gb": round(free_gb(ring), 1),
        "min_free_gb": cfg.min_free_gb,
        "retention_h": cfg.retention_h,
        "segmentos": len(segs),
        "ring_bytes": dir_size_bytes(ring),
        "camaras_con_segmentos": {c: len(v) for c, v in sorted(cov.items())},
    }
    _print_json(out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="campania",
                                description="Campaña de recall (evidencia independiente)")
    p.add_argument("--root", default=None, help="raíz del proyecto")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="graba segmentos (producción)")
    r.add_argument("--cameras", default="", help="ids separados por coma (def. todas)")
    r.set_defaults(func=cmd_record)

    s = sub.add_parser("stop", help="pide parada ordenada")
    s.set_defaults(func=cmd_stop)

    st = sub.add_parser("status", help="estado del grabador/puller")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_status)

    pl = sub.add_parser("pull", help="trae segmentos y snapshot de BD (dev)")
    pl.add_argument("--no-db", action="store_true")
    pl.add_argument("--db-only", action="store_true")
    pl.set_defaults(func=cmd_pull)

    o = sub.add_parser("oracle", help="analiza segmentos y construye pases (dev)")
    o.add_argument("--force", action="store_true", help="ignora la caché")
    o.add_argument("--max-segments", type=int, default=0)
    o.add_argument("--cam", default=None)
    o.set_defaults(func=cmd_oracle)

    rp = sub.add_parser("report", help="cruza con producción y pinta el informe")
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(func=cmd_report)

    d = sub.add_parser("doctor", help="diagnóstico de anillo y disco")
    d.set_defaults(func=cmd_doctor)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
