"""Comprobaciones que ejecuta la UI de laboratorio (``/rf/lab``).

Cada comprobación es un subproceso acotado (``nice -n 19`` si existe) sobre el mismo
intérprete del servidor; nunca abre puertos ni toca servicios/datos de producción.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid

OUT_ROOT_DEFAULT = "/tmp/opencode/josvision-labui"


def find_repo_root() -> str | None:
    env = os.environ.get("JOSVISION_REPO_ROOT")
    if env and os.path.isfile(os.path.join(env, "labs", "josvision", "verify_lab00.py")):
        return os.path.abspath(env)
    here = os.path.abspath(os.path.dirname(__file__))
    cur = here
    for _ in range(8):
        cand = os.path.join(cur, "labs", "josvision", "verify_lab00.py")
        if os.path.isfile(cand):
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return None


def _prefix():
    nice = shutil.which("nice")
    return [nice, "-n", "19"] if nice else []


def _abs_pythonpath(value: str) -> str:
    base = os.getcwd()
    parts = []
    for p in (value or "").split(os.pathsep):
        if not p:
            continue
        parts.append(p if os.path.isabs(p) else os.path.abspath(os.path.join(base, p)))
    return os.pathsep.join(parts)


def run_cmd(cmd, *, env=None, cwd=None, timeout=900):
    full = _prefix() + [str(c) for c in cmd]
    e = os.environ.copy()
    if e.get("PYTHONPATH"):
        e["PYTHONPATH"] = _abs_pythonpath(e["PYTHONPATH"])
    if env:
        e.update(env)
    try:
        p = subprocess.run(full, capture_output=True, text=True, timeout=timeout, env=e,
                           cwd=cwd or None)
        return {"returncode": p.returncode, "stdout": p.stdout or "", "stderr": p.stderr or ""}
    except subprocess.TimeoutExpired as exc:
        return {"returncode": 124, "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "stderr": f"timeout tras {timeout} s"}
    except Exception as exc:  # noqa: BLE001
        return {"returncode": 127, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}


def tail(text: str, n: int = 4000) -> str:
    text = text or ""
    return text[-n:]


def _last_json(stdout: str):
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    return None


def _rid(prefix):
    return f"{prefix}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _module_check(ctx, module_cmd, expect_schema, evaluate):
    out = ctx["out_root"]
    os.makedirs(out, exist_ok=True)
    cmd = [ctx["python"], "-m", "josvision_lab", *module_cmd]
    r = run_cmd(cmd, cwd=ctx["repo_root"])
    data = _last_json(r["stdout"])
    if r["returncode"] == 0 and isinstance(data, dict) and data.get("schema") == expect_schema:
        ok, detail = evaluate(data)
        status = "passed" if ok else "failed"
        return {"status": status, "summary": detail, "log": tail(r["stdout"] + "\n" + r["stderr"])}
    return {"status": "failed",
            "summary": {"error": "salida no válida o código de salida != 0",
                        "returncode": r["returncode"], "parsed": data is not None},
            "log": tail(r["stdout"] + "\n" + r["stderr"])}


def check_live_synthetic(ctx):
    out = os.path.join(ctx["out_root"], "live-syn-" + _rid("x"))
    rid = _rid("ui")
    cmd = [ctx["python"], "-m", "josvision_lab", "live-run", "--synthetic",
           "--out", out, "--run-id", rid, "--hud", "html", "--quiet"]
    r = run_cmd(cmd, cwd=ctx["repo_root"])
    data = _last_json(r["stdout"]) or {}
    ok = (r["returncode"] == 0 and data.get("ok") is True and int(data.get("samples") or 0) > 100
          and data.get("calls_per_emitted_frame") == 1.0)
    summary = {k: data.get(k) for k in ("mode", "samples", "events", "effective_fps",
                                        "inference_calls", "calls_per_emitted_frame",
                                        "delay_us", "delay_err_us")}
    summary["run_dir"] = data.get("run_dir")
    summary["hud_html"] = data.get("hud_html")
    return {"status": "passed" if ok else "failed", "summary": summary,
            "log": tail(r["stdout"] + "\n" + r["stderr"])}


def check_live_replay(ctx):
    out = os.path.join(ctx["out_root"], "live-rep-" + _rid("x"))
    rid, rep = _rid("orig"), _rid("rep")
    r1 = run_cmd([ctx["python"], "-m", "josvision_lab", "live-run", "--synthetic",
                  "--out", out, "--run-id", rid, "--hud", "none", "--quiet"], cwd=ctx["repo_root"])
    if r1["returncode"] != 0:
        return {"status": "failed", "summary": {"step": "live-run", "returncode": r1["returncode"]},
                "log": tail(r1["stdout"] + "\n" + r1["stderr"])}
    r2 = run_cmd([ctx["python"], "-m", "josvision_lab", "replay",
                  "--run-dir", os.path.join(out, rid), "--out", out, "--run-id", rep],
                 cwd=ctx["repo_root"], env={"JOSVISION_FORBID_PROVIDER": "1"})
    r3 = run_cmd([ctx["python"], "-m", "josvision_lab", "compare",
                  os.path.join(out, rid), os.path.join(out, rep)], cwd=ctx["repo_root"])
    cmp = _last_json(r3["stdout"]) or {}
    ok = r2["returncode"] == 0 and r3["returncode"] == 0 and cmp.get("equivalent") is True
    return {"status": "passed" if ok else "failed",
            "summary": {"replay_rc": r2["returncode"], "compare_rc": r3["returncode"],
                        "equivalent": cmp.get("equivalent"), "differences": cmp.get("differences")},
            "log": tail(r1["stderr"] + "\n" + r2["stdout"] + "\n" + r3["stdout"])}


def check_lab02(ctx):
    def ev(d):
        lc = d.get("live_camera", {})
        flt = d.get("filters", {})
        ok = (lc.get("inference_calls") == 9 and lc.get("frozen_frames") == 1
              and flt.get("direct", {}).get("delay_us") == 0
              and flt.get("ema", {}).get("delay_us") == 99_999
              and flt.get("one_euro_beta0", {}).get("delay_us") == 33_333)
        return ok, {"live_camera": lc, "filters": flt,
                    "delay_calibration": d.get("delay_calibration"),
                    "latency_analysis": d.get("latency_analysis")}
    return _module_check(ctx, ["lab02-synthetic"], "josvision.lab02.synthetic/1", ev)


def check_lab03(ctx):
    def ev(d):
        bm, q, fz = d.get("body_motion", {}), d.get("quietness", {}), d.get("freeze", {})
        c = fz.get("counts", {})
        ok = (bm.get("arm_speed_within_20pct") is True and bm.get("arm_only_camera_flag") is False
              and bm.get("coherent_translation_flagged") is True
              and q.get("mannequin_below_threshold") is True
              and c.get("false_eliminations") == 0 and c.get("omissions") == 0)
        return ok, {"body_motion": bm, "quietness": q, "freeze": fz}
    return _module_check(ctx, ["lab03-synthetic"], "josvision.lab03.synthetic/1", ev)


def check_lab04(ctx):
    def ev(d):
        tr, fl, sy, rd = d.get("tracking", {}), d.get("floor", {}), d.get("sync", {}), d.get("rounds", {})
        c = rd.get("counts", {})
        ok = (tr.get("clean_two_lanes", {}).get("fragments") == 0
              and tr.get("recovered_after_occlusion", {}).get("recovered", 0) >= 1
              and fl.get("camera_moved_5cm_detected") is True
              and (fl.get("validation", {}).get("max") or 0) < 1e-6
              and sy.get("audio_delay", {}).get("usable") is True
              and sy.get("desfase_200ms_verdict") == "penalizable"
              and c.get("false_sanctions") == 0 and c.get("omissions") == 0)
        return ok, {"tracking": tr, "floor": fl, "sync": sy, "rounds": rd}
    return _module_check(ctx, ["lab04-synthetic"], "josvision.lab04.synthetic/1", ev)


def check_lab05(ctx):
    def ev(d):
        ch, sh, rh, va = d.get("choreo", {}), d.get("shape", {}), d.get("rhythm", {}), d.get("validate", {})
        ok = (ch.get("valid") is True and bool(ch.get("invalid_example_errors"))
              and (sh.get("scale_invariant_same") or 0) > 0.95
              and (sh.get("opposite_side_shape") or 1) < 0.5
              and sh.get("hidden_shape_score") is None
              and rh.get("late_300ms_mean_us") == 300_000
              and rh.get("uncertain_evaluated") is False
              and rh.get("aligned_shift_us") == 300_000
              and va.get("always_abstains") is False)
        return ok, {"choreo": ch, "shape": sh, "rhythm": rh, "validate": va}
    return _module_check(ctx, ["lab05-synthetic"], "josvision.lab05.synthetic/1", ev)


def check_tests(ctx):
    root = ctx.get("repo_root")
    if not root:
        return {"status": "skipped", "summary": {"reason": "repo_root no disponible"}, "log": ""}
    probe = run_cmd([ctx["python"], "-m", "pytest", "--version"], timeout=30)
    if probe["returncode"] != 0:
        return {"status": "skipped",
                "summary": {"reason": "pytest no instalado en este intérprete",
                            "detalle": tail(probe["stderr"], 400)}, "log": ""}
    tests_dir = os.path.join(root, "labs", "josvision", "tests")
    r = run_cmd([ctx["python"], "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 "--confcutdir", tests_dir, "--rootdir", tests_dir, tests_dir],
                cwd=root, timeout=1200)
    last = ""
    for line in reversed(r["stdout"].splitlines()):
        if line.strip():
            last = line.strip()
            break
    return {"status": "passed" if r["returncode"] == 0 else "failed",
            "summary": {"summary": last, "returncode": r["returncode"]},
            "log": tail(r["stdout"] + "\n" + r["stderr"])}


def check_verify_lab00(ctx):
    root = ctx.get("repo_root")
    if not root:
        return {"status": "skipped", "summary": {"reason": "repo_root no disponible"}, "log": ""}
    out = os.path.join(ctx["out_root"], "verify-" + _rid("x"))
    r = run_cmd([ctx["python"], os.path.join(root, "labs", "josvision", "verify_lab00.py"),
                 "--out", out], cwd=root, timeout=1800)
    ok = r["returncode"] == 0 and "RESULTADO: PASS" in r["stdout"]
    steps = {}
    for line in r["stdout"].splitlines():
        if line.startswith("[OK ") or line.startswith("[FAIL"):
            parts = line.split("]", 1)
            steps[parts[1].strip() if len(parts) > 1 else line] = line[:4].strip("[] ")
    return {"status": "passed" if ok else "failed",
            "summary": {"returncode": r["returncode"], "steps": steps, "results_dir": out},
            "log": tail(r["stdout"] + "\n" + r["stderr"])}


def check_live_real(ctx):
    model = ctx.get("model")
    if not model:
        return {"status": "skipped",
                "summary": {"reason": "puerta 1 PENDIENTE o sin --model al arrancar labui"},
                "log": ""}
    if not os.path.isfile(model):
        return {"status": "failed", "summary": {"error": f"no existe el modelo: {model}"}, "log": ""}
    out = os.path.join(ctx["out_root"], "live-real-" + _rid("x"))
    rid = _rid("real")
    cmd = [ctx["python"], "-m", "josvision_lab", "live-run",
           "--camera", str(ctx.get("camera", "0")), "--model", model,
           "--profile", str(ctx.get("profile", "labs/josvision/profiles/lab01.json")),
           "--out", out, "--run-id", rid, "--hud", "none", "--quiet",
           "--duration-s", str(ctx.get("duration_s", 10))]
    r = run_cmd(cmd, cwd=ctx["repo_root"], timeout=300)
    data = _last_json(r["stdout"]) or {}
    ok = r["returncode"] == 0 and data.get("ok") is True
    summary = {k: data.get(k) for k in ("mode", "samples", "events", "effective_fps",
                                        "delay_us", "delay_err_us")}
    if not ok:
        summary["error"] = data.get("error") or tail(r["stderr"], 500)
    return {"status": "passed" if ok else "failed",
            "summary": summary, "log": tail(r["stdout"] + "\n" + r["stderr"])}


CHECKS = [
    {"id": "live-synthetic", "title": "M1 · live-run sintético (HUD + registro)",
     "description": "Cámara y postura sintéticas por la misma tubería; escribe ejecución reproducible y HUD HTML.",
     "run": check_live_synthetic},
    {"id": "live-replay", "title": "M1 · reproducción sin proveedor",
     "description": "Reproduce la ejecución sintética con el proveedor prohibido y compara (debe ser equivalente).",
     "run": check_live_replay},
    {"id": "lab02-synthetic", "title": "M2 · LAB02 (destello, buzones, filtros, latencia)",
     "description": "Valores esperados: 9 inferencias/10 fotogramas, 1 congelado, EMA 99 999 µs, 1-euro 33 333 µs.",
     "run": check_lab02},
    {"id": "lab03-synthetic", "title": "M3 · LAB03 (movimiento corporal y Dance Freeze)",
     "description": "Oráculo de velocidad por brazo, sospecha de cámara, umbral de quietud y rondas sin falsas sanciones.",
     "run": check_lab03},
    {"id": "lab04-synthetic", "title": "M4 · LAB04 (carriles, suelo, sincronía, rondas)",
     "description": "Carriles sin fusión, homografía <1e-6, cámara movida 5 cm, desfase 200 ms y rondas 1-2-3-pared.",
     "run": check_lab04},
    {"id": "lab05-synthetic", "title": "M5 · LAB05 (coreografía, forma/amplitud, ritmo, validación)",
     "description": "Coreografía como datos, invariancia a escala, +300 ms detectado, ambiguos sin puntuar.",
     "run": check_lab05},
    {"id": "tests", "title": "Suite de pruebas del laboratorio (pytest)",
     "description": "Ejecuta labs/josvision/tests contra el intérprete actual (requiere pytest y checkout).",
     "run": check_tests, "heavy": True},
    {"id": "verify-lab00", "title": "Verificador integral verify_lab00.py",
     "description": "Build, instalación limpia, reproducibilidad, informe, tests, plan y regresión (≈2-3 min).",
     "run": check_verify_lab00, "heavy": True},
    {"id": "live-real", "title": "M1 · live-run con cámara real (10 s)",
     "description": "Solo si labui se arrancó con --model (pesos aprobados, puerta 1). Usa --camera y --profile.",
     "run": check_live_real, "needs_model": True},
]


def check_defs_public():
    return [{"id": c["id"], "title": c["title"], "description": c["description"],
             "heavy": bool(c.get("heavy")), "needs_model": bool(c.get("needs_model"))}
            for c in CHECKS]
