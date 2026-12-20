"""CLI del laboratorio: ``python -m josvision_lab {run,replay,compare,report,video-extract,evaluate,no-provider} ...``"""
from __future__ import annotations

import argparse
import json
import sys

from .scenarios import CATALOG


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="josvision_lab")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="genera una ejecución sintética")
    r.add_argument("--scenario", required=True, choices=sorted(CATALOG))
    r.add_argument("--out", required=True, help="directorio raíz de resultados (se crea)")
    r.add_argument("--run-id", required=True)
    rp = sub.add_parser("replay", help="reproduce una ejecución guardada SIN proveedor")
    rp.add_argument("--run-dir", required=True)
    rp.add_argument("--out", required=True)
    rp.add_argument("--run-id", required=True)
    c = sub.add_parser("compare", help="compara dos ejecuciones (partes deterministas)")
    c.add_argument("a")
    c.add_argument("b")
    rep = sub.add_parser("report", help="regenera report.html de una ejecución")
    rep.add_argument("run_dir")
    ve = sub.add_parser("video-extract", help="LAB01.2: vídeo -> Observation(recorded) + revisión")
    ve.add_argument("--video", required=True)
    ve.add_argument("--model", required=True)
    ve.add_argument("--profile", required=True)
    ve.add_argument("--out", required=True, help="directorio raíz de resultados (se crea)")
    ve.add_argument("--run-id", required=True)
    ve.add_argument("--every-n", type=int)
    ve.add_argument("--take-name")
    ve.add_argument("--session-id", default="lab01")
    ve.add_argument("--review-video", help="ruta FUERA de Git para la copia de revisión")
    ev = sub.add_parser("evaluate", help="LAB01.4: evalúa intervalos contra referencia")
    ev.add_argument("--run-dir", required=True)
    ev.add_argument("--reference", required=True)
    ev.add_argument("--profile", required=True)
    ev.add_argument("--take")
    ev.add_argument("--out")
    np_ = sub.add_parser("no-provider", help="LAB01.5: reproduce sin proveedor y mide recursos")
    np_.add_argument("--run-dir", required=True)
    np_.add_argument("--out", required=True)
    np_.add_argument("--run-id", required=True)
    np_.add_argument("--out-json")
    np_.add_argument("--report", action="store_true")
    l02 = sub.add_parser("lab02-synthetic", help="LAB02: demostraciones sintéticas sin cámara ni datos reales")
    l02.add_argument("--out-json", help="escribe el resumen JSON en esta ruta")
    a = p.parse_args(argv)
    if a.cmd == "run":
        from .runner import run_scenario
        res = run_scenario(CATALOG[a.scenario](), a.out, a.run_id)
        print(json.dumps({"run_dir": res["run_dir"], "report": res["run_dir"] + "/report.html",
                          "events": res["summary"]["events_emitted"], "admitted": res["summary"]["admitted"]}))
        return 0
    if a.cmd == "replay":
        from .runner import replay_run
        res = replay_run(a.run_dir, a.out, a.run_id)
        print(json.dumps({"run_dir": res["run_dir"], "events": res["summary"]["events_emitted"]}))
        return 0
    if a.cmd == "compare":
        from .compare import compare_runs
        d = compare_runs(a.a, a.b)
        print(json.dumps({"equivalent": not d, "differences": d[:50], "n_differences": len(d)}))
        return 0 if not d else 1
    if a.cmd == "report":
        from .report import write_report
        print(write_report(a.run_dir))
        return 0
    if a.cmd == "video-extract":
        from .lab01.commands import cmd_video_extract
        return cmd_video_extract(a)
    if a.cmd == "evaluate":
        from .lab01.commands import cmd_evaluate
        return cmd_evaluate(a)
    if a.cmd == "no-provider":
        from .lab01.commands import cmd_no_provider
        return cmd_no_provider(a)
    if a.cmd == "lab02-synthetic":
        from .lab02.commands import cmd_lab02_synthetic
        return cmd_lab02_synthetic(a)
    return 2


if __name__ == "__main__":
    sys.exit(main())
