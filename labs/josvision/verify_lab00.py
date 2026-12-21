#!/usr/bin/env python3
"""Verificador único de LAB00. Desde cualquier directorio:

    python3 labs/josvision/verify_lab00.py [--out <dir NUEVO de resultados>] [--summary <ruta .json>]

Pasos (cada uno aporta su evidencia a <out>/results.json; ≠0 si falla uno obligatorio):
  build    construye ruedas de josvision y josvision-lab desde una COPIA de las fuentes (sin tocar el repo)
  install  venv limpio SIN paquetes del sistema; instala las ruedas sin red ni dependencias
  import   usa el paquete desde un directorio ajeno con ``python -I``: muestra de dónde se importó
  static   el paquete no toca sys.path, entorno, red, hilos ni importa motor
  demo     ejecuta el laboratorio sintético (T01, T11) y genera informes
  replay   reproduce en otro proceso con el proveedor PROHIBIDO y compara
  counts   recuentos con 1, 2 y 3 consumidores
  ext      tercer consumidor (diana) con la misma distribución; huella antes/después
  report   comprobación del informe (contenido automatizado + humo JS en node si existe)
  tests    pytest del paquete y del laboratorio contra las RUEDAS instaladas
  plan     check_plan.py
  regress  tests previos del motor que no usan datos ni servicios + alcance del diff
Los tiempos y rutas del entorno quedan en ``volatile``; nunca en la parte comparada.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PKG = os.path.join(ROOT, "packages", "josvision")
LAB = HERE
SYS_PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
EXPECT_T01 = {"start_us": 1_000_000, "confirmed_at_us": 1_150_000, "end_us": 31_000_000, "closed_at_us": 31_200_000}

results: dict = {"steps": {}, "volatile": {}}
failures: list = []


def run(cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


def step(name):
    def deco(fn):
        t0 = time.time()
        try:
            out = fn()
            ok = bool(out.pop("ok", True)) if isinstance(out, dict) else True
        except Exception as exc:  # noqa: BLE001
            out, ok = {"exception": repr(exc)}, False
        results["steps"][name] = {"ok": ok, **(out or {})}
        results["volatile"][f"{name}_s"] = round(time.time() - t0, 2)
        print(f"[{'OK ' if ok else 'FAIL'}] {name}", flush=True)
        if not ok:
            failures.append(name)
            print("      ", json.dumps(out, ensure_ascii=False)[:1500], flush=True)
        return fn
    return deco


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--summary", help="escribe el resumen versionable (JSON) en esta ruta")
    a = ap.parse_args()
    out = os.path.abspath(a.out or os.path.join("/tmp/opencode", "josvision-lab00-" + time.strftime("%Y%m%dT%H%M%S")))
    if os.path.exists(out) and os.listdir(out):
        print(f"ERROR: {out} ya existe y no está vacío; usa un directorio nuevo", file=sys.stderr)
        return 2
    for d in ("src_copy", "dist", "host", "runs"):
        os.makedirs(os.path.join(out, d), exist_ok=True)
    py = os.path.join(out, "venv", "bin", "python")
    host = os.path.join(out, "host")
    env_clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    rev = run(["git", "-C", ROOT, "rev-parse", "HEAD"]).stdout.strip()
    dirty = bool(run(["git", "-C", ROOT, "status", "--porcelain", "--untracked-files=no", "--", "packages", "labs", "docs/josvision"]).stdout.strip())
    results.update({"lab": "LAB00", "tested_revision": rev, "worktree_dirty_in_scope": dirty,
                    "python_system": run([SYS_PY, "--version"]).stdout.strip()})
    results["volatile"]["out_dir"] = out

    @step("build")
    def _build():
        for name, src in (("josvision", PKG), ("josvision_lab", LAB)):
            dst = os.path.join(out, "src_copy", name)
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "tests", "examples", "tools", ".pytest_cache"))
            r = run([SYS_PY, "-m", "pip", "wheel", "--no-build-isolation", "--no-deps", "--no-index",
                     "--disable-pip-version-check", "-w", os.path.join(out, "dist"), dst], env=env_clean)
            if r.returncode:
                return {"ok": False, "stderr": r.stderr[-800:]}
        wheels = sorted(os.listdir(os.path.join(out, "dist")))
        return {"wheels": {w: sha(os.path.join(out, "dist", w)) for w in wheels}, "ok": len(wheels) == 2}

    @step("install")
    def _install():
        r = run([SYS_PY, "-m", "venv", os.path.join(out, "venv")], env=env_clean)
        if r.returncode:
            return {"ok": False, "stderr": r.stderr[-500:]}
        cfg = open(os.path.join(out, "venv", "pyvenv.cfg")).read()
        i = run([py, "-m", "pip", "install", "--no-index", "--no-deps", "--disable-pip-version-check", "--find-links",
                 os.path.join(out, "dist"), "josvision", "josvision-lab"], env=env_clean, cwd=host)
        lst = run([py, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"], env=env_clean, cwd=host)
        pk = sorted(p["name"] for p in json.loads(lst.stdout))
        return {"ok": i.returncode == 0 and "include-system-site-packages = false" in cfg,
                "installed": pk, "stderr": i.stderr[-400:] if i.returncode else ""}

    @step("import")
    def _import():
        code = ("import sys, josvision, josvision_lab, threading;"
                "print(josvision.__file__);"
                "print(int(any('reconocimientoFacial' in p or 'opencode-worktrees' in p for p in sys.path)));"
                "print(int(any(m=='motor' or m.startswith('motor.') for m in sys.modules)));"
                "print(threading.active_count())")
        r = run([py, "-I", "-c", code], cwd=host, env=env_clean)
        lines = r.stdout.split()
        f = lines[0] if lines else ""
        ok = (r.returncode == 0 and os.path.join(out, "venv") in f and lines[1:] == ["0", "0", "1"])
        return {"ok": ok, "imported_from": f.replace(out, "<out>"), "repo_in_sys_path": lines[1:2], "motor_imported": lines[2:3],
                "threads": lines[3:4], "cwd": "<out>/host", "mode": "python -I", "stderr": r.stderr[-300:]}

    @step("static")
    def _static():
        banned = [r"sys\.path", r"os\.environ", r"getenv", r"import socket", r"import requests", r"import motor", r"from motor",
                  r"threading", r"subprocess", r"urllib", r"\.env\b"]
        hits = []
        for dp, _, names in os.walk(os.path.join(PKG, "src")):
            for n in names:
                if n.endswith(".py"):
                    txt = open(os.path.join(dp, n), encoding="utf-8").read()
                    code = re.sub(r'""".*?"""', "", txt, flags=re.S)
                    code = "\n".join(l.split("#")[0] for l in code.splitlines())
                    for b in banned:
                        if re.search(b, code):
                            hits.append(f"{n}: {b}")
        return {"ok": not hits, "hits": hits, "banned_tokens": banned}

    runs = os.path.join(out, "runs")
    lab = [py, "-I", "-m", "josvision_lab"]

    @step("demo")
    def _demo():
        res = {}
        for sc, rid in (("T01", "demo-T01"), ("T02-staggered", "demo-T02-both"), ("T11", "demo-T11")):
            r = run(lab + ["run", "--scenario", sc, "--out", runs, "--run-id", rid], cwd=host, env=env_clean)
            if r.returncode:
                return {"ok": False, "stderr": r.stderr[-600:]}
            res[rid] = json.loads(r.stdout)
        ev = [json.loads(l) for l in open(os.path.join(runs, "demo-T01", "events.jsonl"))]
        got = {"start_us": ev[0]["start_us"], "confirmed_at_us": ev[0]["at_us"], "end_us": ev[1]["end_us"], "closed_at_us": ev[1]["at_us"]}
        res["T01_episode"] = got
        res["T01_report"] = os.path.join(runs, "demo-T01", "report.html").replace(out, "<out>")
        return {"ok": got == EXPECT_T01 and len(ev) == 2, **res, "expected": EXPECT_T01}

    @step("replay")
    def _replay():
        env = dict(env_clean, JOSVISION_FORBID_PROVIDER="1")
        r = run(lab + ["replay", "--run-dir", os.path.join(runs, "demo-T01"), "--out", runs, "--run-id", "replay-T01"], cwd=host, env=env)
        c = run(lab + ["compare", os.path.join(runs, "demo-T01"), os.path.join(runs, "replay-T01")], cwd=host, env=env_clean)
        # perturbación deliberada en una COPIA: el comparador debe detectarla
        shutil.copytree(os.path.join(runs, "replay-T01"), os.path.join(runs, "replay-T01-tampered"))
        pj = os.path.join(runs, "replay-T01-tampered", "consumers", "paddle.json")
        d = json.load(open(pj)); d["trajectory"][10][1] = 0.999; json.dump(d, open(pj, "w"))
        t = run(lab + ["compare", os.path.join(runs, "demo-T01"), os.path.join(runs, "replay-T01-tampered")], cwd=host, env=env_clean)
        guard = run([py, "-I", "-c", "from josvision_lab.synthetic import SyntheticArmSource as S; from josvision_lab import scenarios as s; S(s.t01_right())"],
                    cwd=host, env=env)
        cmp_ok = c.returncode == 0 and json.loads(c.stdout)["equivalent"]
        return {"ok": r.returncode == 0 and cmp_ok and t.returncode == 1 and guard.returncode != 0,
                "replay_exit": r.returncode, "provider_calls_during_replay": 0 if r.returncode == 0 else None,
                "compare_equivalent": cmp_ok, "tampered_copy_detected": t.returncode == 1,
                "tampered_differences": json.loads(t.stdout)["differences"][:2] if t.stdout else [],
                "provider_guard_trips_if_invoked": guard.returncode != 0, "stderr": r.stderr[-300:]}

    @step("counts")
    def _counts():
        r = run([py, "-I", os.path.join(LAB, "examples", "measure_counts.py")], cwd=host, env=env_clean)
        if r.returncode:
            return {"ok": False, "stderr": r.stderr[-500:]}
        rows = json.loads(r.stdout)
        shapes = [(x["consumers"], x["generator_calls"], x["shared_stage_calls"]) for x in rows]
        return {"ok": shapes == [(1, 641, 0), (2, 641, 641), (3, 641, 641)], "rows": rows}

    @step("ext")
    def _ext():
        site = run([py, "-I", "-c", "import josvision,os;print(os.path.dirname(josvision.__file__))"], cwd=host, env=env_clean).stdout.strip()
        fp = lambda: run([py, "-I", "-c", "import sys,json;from josvision_lab.fingerprint import tree_fingerprint as f;print(json.dumps(f(sys.argv[1])))", site],
                         cwd=host, env=env_clean).stdout.strip()
        before = json.loads(fp()); wheel_before = {w: sha(os.path.join(out, "dist", w)) for w in os.listdir(os.path.join(out, "dist"))}
        shutil.copy(os.path.join(LAB, "examples", "target_zone_consumer.py"), os.path.join(host, "target_zone_consumer.py"))
        r = run([py, "-I", os.path.join(host, "target_zone_consumer.py"), "--run-dir", os.path.join(runs, "demo-T11")], cwd=host, env=env_clean)
        after = json.loads(fp()); wheel_after = {w: sha(os.path.join(out, "dist", w)) for w in os.listdir(os.path.join(out, "dist"))}
        if r.returncode:
            return {"ok": False, "stderr": r.stderr[-600:]}
        o = json.loads(r.stdout)
        acts = [x["t_us"] for x in o["activations"]]
        return {"ok": acts == [1_100_000, 2_200_000] and before == after and wheel_before == wheel_after and site in o["josvision_imported_from"],
                "activations_us": acts, "package_fingerprint_before": before["sha256"], "package_fingerprint_after": after["sha256"],
                "package_files": before["files"], "wheel_sha256_before": wheel_before, "wheel_sha256_after": wheel_after,
                "package_changes": 0 if before == after else 1, "imported_from": o["josvision_imported_from"].replace(out, "<out>")}

    @step("report")
    def _report():
        p = os.path.join(runs, "demo-T01", "report.html")
        text = open(p, encoding="utf-8").read()
        out_ = {"bytes": len(text), "remote_resources": int(bool(re.search(r"(src|href)=[\"']https?://", text)))}
        code = (f"import json;from josvision_lab.report import extract_data;d=extract_data(open({p!r},encoding='utf-8').read());"
                f"s=[json.loads(l) for l in open({os.path.join(runs, 'demo-T01', 'samples.jsonl')!r})];"
                "print(json.dumps({'n':len(d['samples']),'same':all(a['i']==b['obs_id'] and a['t']==b['t_origin_us'] for a,b in zip(d['samples'],s)),'events':len(d['events'])}))")
        c = run([py, "-I", "-c", code], cwd=host, env=env_clean)
        content = json.loads(c.stdout) if c.returncode == 0 else {}
        out_["content_check"] = content
        node = shutil.which("node")
        if node:
            n = run([node, os.path.join(LAB, "tools", "check_report_js.js"), p])
            out_["js_smoke"] = json.loads(n.stdout) if n.returncode == 0 and n.stdout else {"ok": False, "stderr": n.stderr[-300:]}
        else:
            out_["js_smoke"] = {"ok": None, "reason": "node no disponible"}
        out_["real_browser"] = "NO_EJECUTADO (no hay navegador en el entorno)"
        out_["human_visual_review"] = "NO_REALIZADA"
        out_["ok"] = (content.get("same") is True and content.get("n") == 641 and out_["remote_resources"] == 0 and out_["js_smoke"].get("ok") in (True, None))
        return out_

    @step("tests")
    def _tests():
        site = run([py, "-I", "-c", "import site;print(site.getsitepackages()[0])"], cwd=host, env=env_clean).stdout.strip()
        res = {}
        for name, d in (("package", os.path.join(PKG, "tests")), ("lab", os.path.join(LAB, "tests"))):
            junit = os.path.join(out, f"junit-{name}.xml")
            r = run([SYS_PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir", d, "--rootdir", d, f"--junitxml={junit}", d],
                    cwd=host, env=dict(env_clean, PYTHONPATH=site))
            tail = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-300:]
            res[name] = {"exit": r.returncode, "summary": tail}
            if r.returncode:
                res[name]["output_tail"] = r.stdout[-1500:]
        return {"ok": all(v["exit"] == 0 for v in res.values()), "against": "ruedas instaladas en el venv", **res}

    @step("plan")
    def _plan():
        r = run([SYS_PY, os.path.join(LAB, "tools", "check_plan.py"), "--root", ROOT])
        try:
            j = json.loads(r.stdout)
        except Exception:  # noqa: BLE001
            return {"ok": False, "stderr": r.stderr[-400:], "stdout": r.stdout[-400:]}
        return {"ok": j["ok"] and r.returncode == 0, **{k: j[k] for k in ("phases", "subphases", "requirements", "fichas")}, "errors": j["errors"][:20]}

    @step("regress")
    def _regress():
        tests = ["test_face_body_association", "test_stream_contracts", "test_stream_capture", "test_stream_buffer",
                 "test_stream_sampling", "test_plano3d_geometry"]
        r = run([SYS_PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"] + [os.path.join(ROOT, "motor", "tests", t + ".py") for t in tests],
                cwd=ROOT, env=env_clean)
        base = run(["git", "-C", ROOT, "merge-base", "HEAD", "main"]).stdout.strip() or "HEAD"
        files = run(["git", "-C", ROOT, "diff", "--name-only", base, "HEAD"]).stdout.split()
        # Solo cambios versionados o tracked del worktree. Los datos vivos no ignorados
        # (colas, cachés, caras, exports) no pertenecen al alcance de un cambio de código.
        wt = run(["git", "-C", ROOT, "status", "--porcelain", "--untracked-files=no"]).stdout.splitlines()
        files += [l[3:] for l in wt]
        allowed = ("packages/josvision/", "packages/josvision-runtime/", "labs/josvision/",
                   "docs/josvision/", "docs/adr/", "docs/specs/51-", "README.md",
                   "docs/specs/01-requisitos.md", ".gitignore",
                   # RT-00..RT-12 (encargo de tiempo real): defectos en el modo ultimo
                   # fotograma de rf-live y despliegue aislado del runtime/labui.
                   "live/mjpeg-stream.js", "deploy/labui/", "deploy/runtime/",
                   "deploy/systemd/rf-josvision-runtime.service")
        # Excepción puntual autorizada por el operador (2026-12-20): arreglo de --dry-run
        # y reinicios por diff en los scripts de despliegue. No ampliar sin autorización.
        authorized_deploy_fix = ("deploy/deploy_prod.sh", "deploy/ojos/deploy_all.sh", "deploy/ojos/deploy_ojos.sh")
        outside = sorted(f for f in set(files) if not f.startswith(allowed) and f not in authorized_deploy_fix)
        return {"ok": r.returncode == 0 and not outside, "motor_tests": r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:],
                "files_changed": len(set(files)), "outside_allowed_scope": outside, "merge_base": base[:12]}

    ok = not failures
    results["result"] = "PASS" if ok else "FAIL"
    results["failed_steps"] = failures
    os.makedirs(out, exist_ok=True)
    json.dump(results, open(os.path.join(out, "results.json"), "w"), indent=2, ensure_ascii=False)
    print(f"\nRESULTADO: {results['result']}   (resultados: {out}/results.json)")
    print(f"informe HTML: {runs}/demo-T01/report.html")
    if a.summary:
        sm = {k: v for k, v in results.items() if k != "volatile"}
        for s in sm["steps"].values():
            for k in ("stderr", "output_tail", "stdout"):
                s.pop(k, None)
        os.makedirs(os.path.dirname(os.path.abspath(a.summary)), exist_ok=True)
        json.dump(sm, open(a.summary, "w"), indent=2, ensure_ascii=False, sort_keys=True)
        print(f"resumen versionable: {a.summary}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
