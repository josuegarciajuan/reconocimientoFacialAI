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
    l03 = sub.add_parser("lab03-synthetic", help="LAB03: movimiento corporal, quietud y rondas sintéticas")
    l03.add_argument("--out-json", help="escribe el resumen JSON en esta ruta")
    l04 = sub.add_parser("lab04-synthetic", help="LAB04: carriles, suelo, sincronía audible y rondas sintéticas")
    l04.add_argument("--out-json", help="escribe el resumen JSON en esta ruta")
    l05 = sub.add_parser("lab05-synthetic", help="LAB05: coreografía, forma/amplitud, ritmo y validación sintéticas")
    l05.add_argument("--out-json", help="escribe el resumen JSON en esta ruta")
    ui = sub.add_parser("labui", help="catálogo y banco visual en /rf/lab (solo 127.0.0.1)")
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8790)
    ui.add_argument("--model", help="pesos RTMPose ONNX (si se pasa, habilita la prueba real)")
    ui.add_argument("--camera", default="0", help="índice USB o URL RTSP de la cámara")
    ui.add_argument("--profile", default="labs/josvision/profiles/lab01.json")
    ui.add_argument("--out-root", default="/tmp/opencode/josvision-labui")
    ui.add_argument("--repo-root", help="raíz del checkout (se autodetecta si se omite)")
    ui.add_argument("--duration-s", type=float, default=10.0)
    st = sub.add_parser("labui-state", help="estado del catálogo /rf/lab: habilitar gate o invalidar tarjeta")
    st.add_argument("--out-root", default="/tmp/opencode/josvision-labui")
    stsub = st.add_subparsers(dest="state_cmd", required=True)
    st_ready = stsub.add_parser("ready", help="habilita el gate actual tras verificar en OpenCode")
    st_ready.add_argument("--gate", required=True)
    st_ready.add_argument("--revision", default="", help="commit probado (vacíO: HEAD del repo)")
    st_ready.add_argument("--check", action="append", default=[], help="comprobación técnica superada (repetible)")
    st_ready.add_argument("--notes", default="")
    st_inv = stsub.add_parser("invalidate", help="marca obsoleta una aprobación por cambio relevante")
    st_inv.add_argument("--card", required=True)
    st_inv.add_argument("--reason", default="")
    st_status = stsub.add_parser("status", help="resumen legible del estado")
    lr = sub.add_parser("live-run", help="M1: demo en vivo (cámara+pose+HUD+registro); --synthetic sin puerta 1")
    lr.add_argument("--out", required=True, help="directorio raíz de resultados (se crea)")
    lr.add_argument("--run-id", required=True)
    lr.add_argument("--synthetic", action="store_true", help="cámara y postura sintéticas (sin cámara/pesos)")
    lr.add_argument("--camera", default="0", help="índice USB o URL RTSP de la cámara OpenCV")
    lr.add_argument("--model", help="ruta a los pesos RTMPose ONNX (puerta 1)")
    lr.add_argument("--profile", default="labs/josvision/profiles/lab01.json")
    lr.add_argument("--hud", choices=["html", "window", "none"], default="html")
    lr.add_argument("--hud-port", type=int, default=8765)
    lr.add_argument("--hud-out", help="ruta del HTML de HUD (modo sintético/sin servidor)")
    lr.add_argument("--no-serve-html", action="store_true", help="no abre el servidor local del HUD")
    lr.add_argument("--duration-s", type=float)
    lr.add_argument("--max-frames", type=int)
    lr.add_argument("--delay-us", type=int, default=0, help="retraso calibrado de captura (µs)")
    lr.add_argument("--delay-err-us", type=int, default=0, help="error declarado del retraso (µs)")
    lr.add_argument("--session-id", default="lab02-live")
    lr.add_argument("--source-id", default="live-cam-0")
    lr.add_argument("--track-id", default="t0")
    lr.add_argument("--ttl-us", type=int, default=300_000)
    lr.add_argument("--fps", type=float, default=30.0)
    lr.add_argument("--intra-op-threads", type=int, default=2, help="hilos ONNX intra-op (1..2)")
    lr.add_argument("--no-report", action="store_true")
    lr.add_argument("--hud-every-n", type=int, default=1)
    lr.add_argument("--quiet", action="store_true")
    lr.add_argument("--pong", action="store_true", help="M2: pala filtrada (Human Pong) en el HUD")
    lr.add_argument("--pong-side", choices=["left", "right"], default="right")
    lr.add_argument("--filter", choices=["direct", "ema", "one_euro"], default="ema")
    lr.add_argument("--mailbox", action="append", help="M2: nombre:capacidad[:politica] (repetible)")
    lr.add_argument("--flash-pairs-json", help="M2: pares destello (evento, fotograma) µs para calibrar el retraso")
    fl = sub.add_parser("lab02-flash", help="LAB02.1: calibración de retraso con destellos (pares o traza de brillo)")
    fl.add_argument("--pairs-json", help="JSON {\"pairs\": [[t_evento_us, t_fotograma_us], ...]} o lista")
    fl.add_argument("--trace-json", help="JSON {\"times_us\":[...], \"brightness\":[...], \"event_times_us\":[...]}")
    fl.add_argument("--threshold", type=float)
    fl.add_argument("--search-window-us", type=int, default=500_000)
    fl.add_argument("--out-json")
    lt = sub.add_parser("lab02-latency", help="LAB02.4: análisis de latencia física p50/p95/máx (pares o trazas)")
    lt.add_argument("--pairs-json", help="JSON {\"pairs\": [[t_fisico_us, t_pantalla_us], ...]} o lista")
    lt.add_argument("--trace-json", help="JSON {times_us, physical, screen} de la segunda cámara")
    lt.add_argument("--threshold", type=float, default=5.0)
    lt.add_argument("--expected-events", type=int)
    lt.add_argument("--max-latency-us", type=int, default=2_000_000)
    lt.add_argument("--out-json")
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
    if a.cmd == "lab03-synthetic":
        from .lab03.commands import cmd_lab03_synthetic
        return cmd_lab03_synthetic(a)
    if a.cmd == "lab04-synthetic":
        from .lab04.commands import cmd_lab04_synthetic
        return cmd_lab04_synthetic(a)
    if a.cmd == "lab05-synthetic":
        from .lab05.commands import cmd_lab05_synthetic
        return cmd_lab05_synthetic(a)
    if a.cmd == "live-run":
        from .live.run import cmd_live_run
        return cmd_live_run(a)
    if a.cmd == "lab02-flash":
        from .lab02.commands import cmd_lab02_flash
        return cmd_lab02_flash(a)
    if a.cmd == "lab02-latency":
        from .lab02.commands import cmd_lab02_latency
        return cmd_lab02_latency(a)
    if a.cmd == "labui":
        from .labui.server import cmd_labui
        return cmd_labui(a)
    if a.cmd == "labui-state":
        import os
        from .labui.server import find_repo_root
        from .labui.store import LabError, LabStore, default_state_path
        store = LabStore(default_state_path(a.out_root))
        try:
            if a.state_cmd == "ready":
                rev = a.revision
                if not rev:
                    import subprocess
                    root = find_repo_root()
                    if root:
                        r = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"],
                                           capture_output=True, text=True, check=False)
                        rev = r.stdout.strip()
                out = store.gate_ready(a.gate, revision=rev, checks=a.check, notes=a.notes)
                print(json.dumps({"ok": True, "ready": out}, ensure_ascii=False))
            elif a.state_cmd == "invalidate":
                out = store.invalidate_card(a.card, reason=a.reason)
                print(json.dumps({"ok": True, "invalidation": out}, ensure_ascii=False))
            else:
                snap = store.status({})
                print(json.dumps({"ok": True, "current_gate": snap["current_gate"],
                                  "global_blocked": snap["global_blocked"],
                                  "failure": snap["failure"]}, ensure_ascii=False))
        except LabError as exc:
            print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message}},
                             ensure_ascii=False))
            return 1
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
