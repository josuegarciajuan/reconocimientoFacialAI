#!/usr/bin/env python3
"""Verificador integral de la iteracion CORRECTIVA (COR-01 a COR-08).

Modos:
  --quick           regresiones + pruebas COR propias + node/plan + manifiesto (~2 min)
  --functional      quick + suite completa del laboratorio
  --real-model      sonda del proveedor REAL MediaPipe + estado del video humano autorizado
  --integration     pruebas COR-03/04/08 + integracion real del runtime
  --browser         E2E Playwright (A UI + B transporte JVR1 + proveedor real sobre escena artificial)
  --performance     banco A/B reproducible (simulado) + capacidad del modelo REAL 1 camara
  --multicamera     1..N camaras (simulado) + 2 camaras con modelo real (banco corto)
  --stability       estabilidad de software (--seconds; NO acredita 1 h salvo >=3600 s reales)
  --deployment      estado de servicios, readiness, revision cargada y modelo
  --validate-evidence  valida la evidencia de correcciones
  --emit-evidence   escribe los JSON en docs/josvision/evidencia/realtime/correcciones
  --full            quick+functional+real-model+integration+browser+performance+multicamera+deployment
                    (stability corta NO se presenta como la hora de estabilidad)
  --seconds N       duracion para estabilidad/bench (por defecto 60 s en --full)

Codigos de salida:
  0  ejecucion satisfactoria de todos los modos pedidos
  1  alguna prueba fallo
  2  uso/argumentos invalidos
  3  requisito obligatorio BLOQUEADO (p. ej. modelo real ausente o servicio no listo)
  4  ejecucion PARCIAL (PASS_PARCIAL: p. ej. modelo real OK pero sin video humano autorizado)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

LAB = os.path.abspath(os.path.dirname(__file__))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
JOSVISION_SRC = os.path.join(REPO, "packages", "josvision", "src")
LAB_SRC = os.path.join(LAB, "src")
for p in (RUNTIME_SRC, JOSVISION_SRC, LAB_SRC):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

SCHEMA = "josvision.rt-corrections-evidence/1"
EVIDENCE_DIR = os.path.join(REPO, "docs", "josvision", "evidencia", "realtime", "correcciones")
VENV_PY = os.environ.get("JOSVISION_VENV_PYTHON", "/root/.venvs/josvision-runtime/bin/python")
VENV_EXTRALIBS = os.path.join(os.path.dirname(VENV_PY), "..", "extralibs", "usr", "lib",
                              "x86_64-linux-gnu")
MODEL = os.path.join(LAB, "src", "josvision_lab", "labui-assets", "pose_landmarker_lite.task")
LONG_NOTE = ("Las pruebas prolongadas (600 s transporte, 900 s autonomo/3 consumidores, "
             "3600 s estabilidad) se ejecutan con --seconds N /\n"
             "  python3 labs/josvision/verify_realtime.py --transport --seconds 600\n"
             "  python3 labs/josvision/verify_realtime.py --stability --seconds 3600")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _git_head():
    try:
        return subprocess.run(["git", "-C", REPO, "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def _run(cmd, *, cwd=None, timeout=1800, env=None):
    t0 = time.time()
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=e)
        code, out, err = r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        code, out, err = 127, "", f"{type(exc).__name__}: {exc}"
    return {"cmd": " ".join(cmd), "code": code, "passed": code == 0,
            "duration_s": round(time.time() - t0, 2),
            "tail": (out + "\n" + err).strip()[-1500:],
            "stdout_tail": out[-20000:]}


def _last_json(text: str):
    """Ultimo objeto JSON de la salida estandar (las librerias escriben logs en stderr)."""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    try:
        return json.loads((text or "").strip())
    except Exception:  # noqa: BLE001
        return None


def _manifest():
    r = _run([sys.executable, os.path.join(LAB, "tools", "technical_manifest.py")], timeout=60)
    data = _last_json(r["stdout_tail"])
    return data if isinstance(data, dict) else {"error": r["tail"][-300:]}


def _write(path, doc):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _base(revision, fingerprint, command, evidence_level, result, limitations, metrics, extra=None):
    doc = {"schema": SCHEMA, "date": _now(), "revision": revision, "fingerprint": fingerprint,
           "os": platform.platform(), "python": platform.python_version(),
           "evidence_level": evidence_level, "result": result, "limitations": limitations,
           "command": command, "metrics": metrics}
    if extra:
        doc.update(extra)
    return doc


# ---------------------------------------------------------------------------
# Modos
# ---------------------------------------------------------------------------

def mode_quick(out_dir, manifest, *, functional=False):
    py = sys.executable
    steps = {}
    steps["runtime_tests"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=os.path.join(REPO, "packages", "josvision-runtime"),
        env={"PYTHONPATH": "src"}, timeout=900)
    steps["core_tests"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=os.path.join(REPO, "packages", "josvision"),
        env={"PYTHONPATH": "src"}, timeout=600)
    lab_env = {"PYTHONPATH": f"{JOSVISION_SRC}:{RUNTIME_SRC}:{LAB_SRC}"}
    lab_cwd = os.path.join(LAB)
    cor_tests = ["tests/test_cor01_validacion.py", "tests/test_cor01_verificador.py",
                 "tests/test_cor03_camaras.py", "tests/test_cor04_integracion.py",
                 "tests/test_cor08_gate_renewal.py", "tests/test_realtime_lat01.py",
                 "tests/test_labui.py", "tests/test_labui_pose.py"]
    if functional:
        steps["lab_tests"] = _run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                   "--confcutdir=.", "tests"],
                                  cwd=lab_cwd, env=lab_env, timeout=1800)
    else:
        steps["lab_cor_tests"] = _run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                       "--confcutdir=.", *cor_tests],
                                      cwd=lab_cwd, env=lab_env, timeout=900)
    steps["check_bench_js"] = _run(["node", os.path.join(LAB, "tools", "check_bench_js.js")],
                                   timeout=120)
    steps["node_check_mjpeg"] = _run(["node", "--check", os.path.join(REPO, "live", "mjpeg-stream.js")],
                                     timeout=60)
    steps["check_plan"] = _run([py, os.path.join(LAB, "tools", "check_plan.py")], timeout=120)
    steps["py_compile"] = _run(
        [py, "-m", "py_compile",
         os.path.join(LAB, "verify_realtime_corrections.py"),
         os.path.join(LAB, "tools", "rt_browser_cor.py"),
         os.path.join(LAB, "tools", "technical_manifest.py"),
         os.path.join(LAB, "tools", "renew_gate.py")], timeout=60)
    ok = all(v["passed"] for v in steps.values())
    result = "PASS" if ok else "FAIL"
    doc = _base(_git_head(), manifest.get("fingerprint", ""),
                "python3 labs/josvision/verify_realtime_corrections.py --quick",
                "UNIT_TEST", result,
                "Pruebas unitarias/regresiones; no acredita modelo real ni latencia fisica.",
                {"tests": {k: {"passed": v["passed"], "cmd": v["cmd"],
                               "duration_s": v["duration_s"]} for k, v in steps.items()},
                 "manifest": manifest})
    _write(os.path.join(out_dir, "cor01-verificadores.json"), doc)
    return {"result": result, "steps": steps, "doc": doc}


def mode_real_model(out_dir, manifest):
    probe = os.path.join(LAB, "tools", "rt_real_model_probe.py")
    probes = {}
    if not os.path.isfile(VENV_PY):
        doc = _base(_git_head(), manifest.get("fingerprint", ""),
                    "verify_realtime_corrections.py --real-model", "REAL_MODEL", "BLOCKED",
                    "venv del runtime ausente", {"reason": "venv_missing"})
        _write(os.path.join(out_dir, "cor05-modelo-real.json"), doc)
        return {"result": "BLOCKED", "doc": doc}
    env = {"PYTHONPATH": RUNTIME_SRC}
    if os.path.isdir(VENV_EXTRALIBS):
        env["LD_LIBRARY_PATH"] = VENV_EXTRALIBS
    for name, extra in (("synthetic", ["--frames", "30"]),
                        ("image_1", ["--image", os.path.join(REPO, "1.jpg")]),
                        ("image_output", ["--image", os.path.join(REPO, "output.jpg")])):
        r = _run([VENV_PY, probe, *extra], env=env, timeout=300)
        parsed = _last_json(r["stdout_tail"])
        probes[name] = parsed if isinstance(parsed, dict) else {
            "ok": False, "tail": r["tail"][-400:]}
    model_ok = bool(probes.get("synthetic", {}).get("ok"))
    # material de video humano autorizado: si no existe, el seguimiento humano es BLOCKED
    authorized_human = []
    for root in (os.path.join(LAB, "demos"), os.path.join(LAB, "assets")):
        if os.path.isdir(root):
            for dirpath, _d, files in os.walk(root):
                for f in files:
                    if f.lower().endswith((".mp4", ".avi", ".mov", ".mkv")) and \
                            "LICENSE" in os.listdir(dirpath):
                        authorized_human.append(os.path.join(dirpath, f))
    human_blocked = not authorized_human
    result = ("BLOCKED" if not model_ok else
              ("PASS_PARCIAL" if human_blocked else "PASS"))
    doc = _base(
        _git_head(), manifest.get("fingerprint", ""),
        "verify_realtime_corrections.py --real-model", "REAL_MODEL", result,
        ("Proveedor real MediaPipe ejecutado sobre escenas artificiales: acredita que el modelo "
         "real ejecuta en servidor; NO acredita seguimiento de movimiento humano (no hay video "
         "humano autorizado en el repositorio: COR-05 BLOQUEADO)."),
        {"probes": probes, "model": manifest.get("model"),
         "human_video_authorized": authorized_human,
         "human_tracking_status": "BLOCKED_NO_AUTHORIZED_HUMAN_VIDEO"},
        {"human_video_blocked": human_blocked})
    _write(os.path.join(out_dir, "cor05-modelo-real.json"), doc)
    return {"result": result, "model_ok": model_ok, "human_blocked": human_blocked,
            "probes": probes, "doc": doc}


def mode_integration(out_dir, manifest):
    py = sys.executable
    lab_env = {"PYTHONPATH": f"{JOSVISION_SRC}:{RUNTIME_SRC}:{LAB_SRC}"}
    steps = {}
    steps["cor03_camaras"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.",
         "tests/test_cor03_camaras.py"], cwd=LAB, env=lab_env, timeout=600)
    steps["cor04_integracion"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.",
         "tests/test_cor04_integracion.py"], cwd=LAB, env=lab_env, timeout=600)
    steps["cor08_gate_renewal"] = _run(
        [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=.",
         "tests/test_cor08_gate_renewal.py"], cwd=LAB, env=lab_env, timeout=600)
    ok = all(v["passed"] for v in steps.values())
    result = "PASS" if ok else "FAIL"
    doc = _base(_git_head(), manifest.get("fingerprint", ""),
                "verify_realtime_corrections.py --integration",
                "INTEGRATION_TEST", result,
                "Integracion por WebSocket JVR1 con fuente MJPEG controlada y proveedor explicito; "
                "el E2E de navegador con proveedor real se ejecuta en --browser.",
                {"tests": {k: {"passed": v["passed"], "cmd": v["cmd"]} for k, v in steps.items()}})
    _write(os.path.join(out_dir, "cor04-integracion.json"), doc)
    return {"result": result, "steps": steps, "doc": doc}


def mode_browser(out_dir, manifest):
    tool = os.path.join(LAB, "tools", "rt_browser_cor.py")
    env = {"PYTHONPATH": f"{JOSVISION_SRC}:{RUNTIME_SRC}:{LAB_SRC}"}
    res = {}
    for level in ("TRANSPORT_E2E", "REAL_MODEL_E2E"):
        out_file = os.path.join(out_dir, f"browser-{level.lower()}.json")
        r = _run([sys.executable, tool, "--level", level, "--out", out_file, "--timeout", "90"],
                 env=env, timeout=400)
        try:
            data = json.load(open(out_file, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {"ok": False, "error": r["tail"][-600:]}
        res[level] = data
    ok = all(d.get("ok") for d in res.values())
    doc = _base(_git_head(), manifest.get("fingerprint", ""),
                "python3 labs/josvision/tools/rt_browser_cor.py --level REAL_MODEL_E2E",
                "UI_FUNCTIONAL+TRANSPORT_E2E+REAL_MODEL_E2E",
                "PASS" if ok else "FAIL",
                ("Escena artificial controlada; el navegador no ejecuta MediaPipe ni pide "
                 "/live/latest; sin persona real: la precision de seguimiento humano y la latencia "
                 "fisica quedan SIN MEDIR."),
                {"levels": res, "provider_real_used": True, "human_subject_present": False})
    _write(os.path.join(out_dir, "cor06-e2e.json"), doc)
    return {"result": doc["result"], "levels": res, "doc": doc}


def mode_performance(out_dir, manifest, seconds=10.0):
    sys.path.insert(0, LAB)
    import verify_realtime as vr
    bench = {}
    for i in range(3):
        bench[f"compare_run_{i + 1}"] = vr.bench_old_vs_new(out_dir, seconds=seconds)
    rates = vr.bench_rates(out_dir)
    # capacidad REAL del modelo (1 camara, escena artificial)
    real = {}
    if os.path.isfile(VENV_PY):
        env = {"PYTHONPATH": RUNTIME_SRC}
        if os.path.isdir(VENV_EXTRALIBS):
            env["LD_LIBRARY_PATH"] = VENV_EXTRALIBS
        out_file = os.path.join(out_dir, "real-bench-1cam.json")
        r = _run([VENV_PY, os.path.join(LAB, "tools", "rt_real_model_bench.py"),
                  "--cameras", "1", "--seconds", str(max(5.0, seconds)), "--out", out_file],
                 env=env, timeout=300)
        try:
            real = json.load(open(out_file, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            real = {"ok": False, "tail": r["tail"][-400:]}
    before = [bench[f"compare_run_{i + 1}"]["before"]["perception_fps"] for i in range(3)]
    after = [bench[f"compare_run_{i + 1}"]["after"]["perception_fps"] for i in range(3)]
    real_rows = real.get("per_camera") or []
    ok = bool(real.get("ok") and all(x is not None for x in after) and rates["rates"])
    doc = _base(
        _git_head(), manifest.get("fingerprint", ""),
        "python3 labs/josvision/verify_realtime_corrections.py --performance",
        "SYNTHETIC_VIDEO+REAL_MODEL_BENCH", "PASS" if ok else "FAIL",
        ("A/B simulado en banco local (proveedor 5 ms) para comparar MECANISMOS; capacidad del "
         "modelo real medida sobre escena artificial sin persona (no certifica seguimiento "
         "humano ni latencia fisica). Host compartido: cifras no extrapolables."),
        {"compare_runs": bench,
         "before_perception_fps": before, "after_perception_fps": after,
         "source_rates": rates.get("rates"), "real_model_1cam": real,
         "real_model_per_camera": real_rows,
         "real_model_profile_note": ("verdict_satisfied=false por quality_below_min (sin persona) "
                                     "y source_timing_unknown (MJPEG sin t_origin)")})
    _write(os.path.join(out_dir, "cor07-rendimiento.json"), doc)
    return {"result": doc["result"], "doc": doc, "real": real}


def mode_multicamera(out_dir, manifest, seconds=6.0):
    sys.path.insert(0, LAB)
    import verify_realtime as vr
    sim = vr.bench_multicamera(out_dir)
    real_runs = []
    if os.path.isfile(VENV_PY):
        env = {"PYTHONPATH": RUNTIME_SRC}
        if os.path.isdir(VENV_EXTRALIBS):
            env["LD_LIBRARY_PATH"] = VENV_EXTRALIBS
        for n in (2, 3):
            out_file = os.path.join(out_dir, f"real-bench-{n}cam.json")
            r = _run([VENV_PY, os.path.join(LAB, "tools", "rt_real_model_bench.py"),
                      "--cameras", str(n), "--seconds", str(seconds), "--out", out_file],
                     env=env, timeout=300)
            try:
                data = json.load(open(out_file, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                data = {"ok": False, "tail": r["tail"][-400:]}
            real_runs.append(data)
    doc = _base(
        _git_head(), manifest.get("fingerprint", ""),
        "python3 labs/josvision/verify_realtime_corrections.py --multicamera",
        "SYNTHETIC_VIDEO+REAL_MODEL_BENCH", "PASS" if sim.get("runs") else "FAIL",
        ("Multicamara con proveedor SIMULADO (planificador/equidad) y con modelo REAL en banco "
         "corto con escena artificial; no acredita capacidad multicamara con personas reales."),
        {"simulated": sim, "real_model_runs": real_runs,
         "note": "las cifras reales son de banco corto en host compartido"})
    _write(os.path.join(out_dir, "cor07-multicamara.json"), doc)
    return {"result": doc["result"], "doc": doc, "sim": sim, "real": real_runs}


def mode_stability(out_dir, manifest, seconds=60.0):
    sys.path.insert(0, LAB)
    import verify_realtime as vr
    r = vr.step_stability(out_dir, seconds)
    doc = _base(
        _git_head(), manifest.get("fingerprint", ""),
        f"python3 labs/josvision/verify_realtime_corrections.py --stability --seconds {seconds}",
        "SYNTHETIC_VIDEO", r.get("result", "FAIL"),
        ("Estabilidad de software con fuente sintetica y proveedor simulado; "
         + ("acredita 1 h real" if r["summary"].get("certifies_1h") else
            "NO acredita 1 h (duracion inferior a 3600 s reales)") + "; sin latencia fisica."),
        r.get("summary") or {}, {"requested_seconds": seconds,
                                 "certifies_1h": bool(r["summary"].get("certifies_1h"))})
    _write(os.path.join(out_dir, "cor07-estabilidad.json"), doc)
    return {"result": doc["result"], "doc": doc}


def mode_deployment(out_dir, manifest):
    import urllib.request
    checks: dict = {}
    services = {}
    for svc in ("rf-live", "rf-labui", "rf-josvision-runtime"):
        r = _run(["systemctl", "is-active", svc], timeout=15)
        services[svc] = (r["tail"].strip() or "unknown").splitlines()[0]
    checks["services"] = services
    try:
        with urllib.request.urlopen("http://127.0.0.1:8795/readyz", timeout=3) as r:
            checks["runtime_readyz"] = json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001
        checks["runtime_readyz"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8795/status", timeout=5) as r:
            st = json.loads(r.read().decode())
            checks["runtime_status"] = {
                "service_active": (st.get("readiness") or {}).get("service_active"),
                "provider_real_available": (st.get("readiness") or {}).get("provider_real_available"),
                "model_loaded": (st.get("readiness") or {}).get("model_loaded"),
                "revision": (st.get("readiness") or {}).get("revision"),
                "fingerprint": (st.get("readiness") or {}).get("fingerprint"),
                "sessions": len(st.get("sessions") or []),
            }
    except Exception as exc:  # noqa: BLE001
        checks["runtime_status"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8790/rf/lab/api/status", timeout=5) as r:
            st = json.loads(r.read().decode())
            env = st.get("env") or {}
            rt = env.get("realtime") or {}
            checks["labui"] = {
                "loaded_revision": (env.get("loaded") or {}).get("revision"),
                "loaded_check": env.get("loaded_check"),
                "realtime_enabled": rt.get("enabled"),
                "runtime_available": rt.get("runtime_available"),
                "provider_real_available": rt.get("provider_real_available"),
                "ready": rt.get("ready"),
                "model": rt.get("model"),
                "current_gate": st.get("current_gate"),
                "gates": {g["id"]: g["status"] for g in st.get("gates") or []},
            }
    except Exception as exc:  # noqa: BLE001
        checks["labui"] = {"error": f"{type(exc).__name__}: {exc}"}
    r = _run([sys.executable, os.path.join(LAB, "tools", "verify_loaded_revision.py"),
              "--url", "http://127.0.0.1:8790/rf/lab/api/status", "--repo-root", REPO],
             timeout=30)
    checks["loaded_revision_check"] = {"passed": r["passed"], "tail": r["tail"][-500:]}
    # Marcador de revision cargada del runtime (escrito SOLO tras readiness OK)
    marker_path = "/var/lib/josvision-runtime/loaded-revision.json"
    disk_head = _git_head()
    try:
        from josvision_runtime.revision import RuntimeMarker
        current = RuntimeMarker.capture(REPO, ["packages/josvision-runtime/src/josvision_runtime"],
                                        component="josvision-runtime")
        marker = json.load(open(marker_path, encoding="utf-8"))
        # El codigo CARGADO por el proceso es el del marcador: coincide con el del
        # disco si su fingerprint de runtime es igual (aunque HEAD avance por docs).
        fingerprint_match = bool(marker.get("fingerprint") and
                                 marker.get("fingerprint") == current.fingerprint)
        revision_match = bool(marker.get("revision") and marker.get("revision") == disk_head)
        checks["runtime_loaded_marker"] = {
            "path": marker_path,
            "revision": marker.get("revision"),
            "revision_matches_disk": revision_match,
            "fingerprint_matches_disk": fingerprint_match,
            "disk_runtime_fingerprint": current.fingerprint,
            "fingerprint": marker.get("fingerprint"),
            "started_at_iso": marker.get("started_at_iso"),
            "pid": marker.get("pid"),
        }
    except Exception as exc:  # noqa: BLE001
        checks["runtime_loaded_marker"] = {"error": f"{type(exc).__name__}: {exc}"}
    loaded = checks.get("runtime_loaded_marker") or {}
    marker_ok = bool(loaded.get("fingerprint_matches_disk") or loaded.get("revision_matches_disk"))
    ok = (all(v == "active" for v in services.values())
          and (checks["runtime_readyz"] or {}).get("ready") is True
          and checks["loaded_revision_check"]["passed"]
          and marker_ok)
    blocked = not ok
    doc = _base(_git_head(), manifest.get("fingerprint", ""),
                "python3 labs/josvision/verify_realtime_corrections.py --deployment",
                "DEPLOYED_SERVICE", "PASS" if ok else "BLOCKED",
                ("Comprobacion en vivo de los servicios desplegados; la aprobacion humana de "
                 "LAT-01 no se toca."),
                checks)
    _write(os.path.join(out_dir, "cor08-despliegue.json"), doc)
    ready = (checks["runtime_readyz"] or {}).get("ready") is True
    doc02 = _base(_git_head(), manifest.get("fingerprint", ""),
                  "python3 labs/josvision/verify_realtime_corrections.py --deployment",
                  "DEPLOYED_SERVICE", "PASS" if ready else "BLOCKED",
                  ("Estados independientes del servicio runtime (servicio activo, proveedor real "
                   "disponible, modelo cargado, sesiones) y verdad del laboratorio sobre runtime "
                   "habilitado/proveedor real."),
                  {"runtime_readyz": checks["runtime_readyz"],
                   "runtime_status": checks.get("runtime_status"),
                   "labui": checks.get("labui"),
                   "model": manifest.get("model"),
                   "provider_selection": ("auto/real exige proveedor real; un proveedor real no "
                                          "disponible devuelve error explicito (probado en "
                                          "test_cor04_integracion.py::test_real_provider_unavailable_is_explicit_error)")})
    _write(os.path.join(out_dir, "cor02-runtime.json"), doc02)
    return {"result": doc["result"], "blocked": blocked, "doc": doc}


def mode_validate_evidence(evidence_dir=EVIDENCE_DIR):
    required = ["cor01-verificadores.json", "cor02-runtime.json", "cor03-fuentes.json",
                "cor04-integracion.json", "cor05-modelo-real.json", "cor06-e2e.json",
                "cor07-rendimiento.json", "cor08-despliegue.json", "correcciones-summary.json"]
    errors = []
    files = []
    if not os.path.isdir(evidence_dir):
        return {"ok": False, "errors": [f"no existe {evidence_dir}"], "files": []}
    allowed = ("PASS", "PASS_PARCIAL", "FAIL", "BLOCKED", "NOT_RUN")
    for name in sorted(os.listdir(evidence_dir)):
        if not name.endswith(".json"):
            continue
        files.append(name)
        try:
            doc = json.load(open(os.path.join(evidence_dir, name), encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: JSON invalido: {exc}")
            continue
        if name in ("correcciones-summary.json", "hashes.json", "realtime-summary.json",
                    "manifest.json"):
            continue
        if not isinstance(doc, dict):
            errors.append(f"{name}: no es un objeto")
            continue
        for key in ("schema", "date", "revision", "fingerprint", "evidence_level", "result",
                    "limitations", "command", "metrics"):
            if key not in doc:
                errors.append(f"{name}: falta '{key}'")
        if doc.get("result") not in allowed:
            errors.append(f"{name}: result invalido {doc.get('result')!r}")
        metrics = doc.get("metrics") or {}
        if doc.get("result") == "PASS":
            tests = metrics.get("tests")
            if isinstance(tests, dict):
                for k, v in tests.items():
                    if not isinstance(v, dict) or v.get("passed") is not True:
                        errors.append(f"{name}: PASS con paso no superado {k}")
            if metrics.get("certifies_1h") is True and \
                    (metrics.get("seconds_effective") or 0) < 3590:
                errors.append(f"{name}: declara 1 h sin duracion real")
        if "human_tracking_status" in metrics and doc.get("result") == "PASS":
            if metrics["human_tracking_status"].startswith("BLOCKED"):
                errors.append(f"{name}: PASS ocultando COR-05 bloqueado")
    for req in required:
        if req not in files:
            errors.append(f"falta {req}")
    return {"ok": not errors, "errors": errors, "files": files}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    for flag in ("quick", "functional", "real-model", "integration", "browser", "performance",
                 "multicamera", "stability", "deployment", "validate-evidence",
                 "emit-evidence", "full"):
        ap.add_argument("--" + flag, action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--seconds", type=float, default=0.0)
    ap.add_argument("--evidence-dir", default="")
    args = ap.parse_args(argv)
    modes = [m for m in ("quick", "functional", "real-model", "integration", "browser",
                         "performance", "multicamera", "stability", "deployment",
                         "validate-evidence") if getattr(args, m.replace("-", "_"))]
    if not modes and not args.emit_evidence:
        ap.error("indica al menos un modo (o --full)")
        return 2
    out_dir = args.out or os.path.join("/tmp/opencode", f"josvision-cor-{int(time.time())}")
    os.makedirs(out_dir, exist_ok=True)
    evidence_dir = args.evidence_dir or EVIDENCE_DIR
    manifest = _manifest()
    if args.full:
        args.quick = args.functional = args.real_model = args.integration = True
        args.browser = args.performance = args.multicamera = args.deployment = True
        if args.seconds and args.seconds != 60.0:
            args.stability = True
    outcomes: dict = {}
    if args.quick:
        outcomes["quick"] = mode_quick(out_dir, manifest, functional=False)
        print(f"[cor] quick: {outcomes['quick']['result']}")
    if args.functional:
        outcomes["functional"] = mode_quick(out_dir, manifest, functional=True)
        print(f"[cor] functional: {outcomes['functional']['result']}")
    if args.real_model:
        outcomes["real-model"] = mode_real_model(out_dir, manifest)
        print(f"[cor] real-model: {outcomes['real-model']['result']}")
    if args.integration:
        outcomes["integration"] = mode_integration(out_dir, manifest)
        print(f"[cor] integration: {outcomes['integration']['result']}")
    if args.browser:
        outcomes["browser"] = mode_browser(out_dir, manifest)
        print(f"[cor] browser: {outcomes['browser']['result']}")
    if args.performance:
        outcomes["performance"] = mode_performance(out_dir, manifest,
                                                   seconds=args.seconds or 10.0)
        print(f"[cor] performance: {outcomes['performance']['result']}")
    if args.multicamera:
        outcomes["multicamera"] = mode_multicamera(out_dir, manifest,
                                                   seconds=max(3.0, min(args.seconds or 6.0, 10.0)))
        print(f"[cor] multicamera: {outcomes['multicamera']['result']}")
    if args.stability:
        outcomes["stability"] = mode_stability(out_dir, manifest, seconds=args.seconds or 60.0)
        print(f"[cor] stability ({args.seconds or 60.0}s): {outcomes['stability']['result']}")
    if args.deployment:
        outcomes["deployment"] = mode_deployment(out_dir, manifest)
        print(f"[cor] deployment: {outcomes['deployment']['result']}")
    # rastrear COR-03 fuentes desde quick lab tests si existe
    try:
        cor03_src = json.load(open(os.path.join(out_dir, "cor01-verificadores.json"),
                                   encoding="utf-8"))
        doc03 = _base(cor03_src["revision"], cor03_src["fingerprint"],
                      "python3 labs/josvision/verify_realtime_corrections.py --integration",
                      "INTEGRATION_TEST",
                      cor03_src["metrics"]["tests"].get("lab_cor_tests", {}).get("passed")
                      and "PASS" or "FAIL",
                      "Resolucion de camaras por instancia y aislamiento RF/Ojos (pruebas COR-03); "
                      "la camara fisica del usuario no se usa.",
                      {"tests": {"lab_cor_tests": cor03_src["metrics"]["tests"].get("lab_cor_tests")},
                       "camera_sources": manifest.get("camera_notes", "configurable por instancia")})
        _write(os.path.join(out_dir, "cor03-fuentes.json"), doc03)
    except Exception:  # noqa: BLE001
        pass
    if args.validate_evidence:
        v = mode_validate_evidence(args.evidence_dir or EVIDENCE_DIR)
        outcomes["validate-evidence"] = {"result": "PASS" if v["ok"] else "FAIL", "doc": v}
        print(f"[cor] validate-evidence: {outcomes['validate-evidence']['result']}")

    results = {
        "schema": "josvision.rt-corrections-summary/1", "date": _now(),
        "revision": _git_head(), "fingerprint": manifest.get("fingerprint"),
        "manifest": manifest, "out_dir": out_dir,
        "modes": {k: v.get("result") for k, v in outcomes.items()},
        "long_duration_note": LONG_NOTE,
        "physical_status": {
            "PHYSICAL_LATENCY": "SIN MEDIR",
            "HUMAN_VIDEO_TRACKING": "BLOCKED_NO_AUTHORIZED_HUMAN_VIDEO",
        },
        "lat01_approval": "NO_APROBADA (requiere decision humana y latencia fisica)",
        "g2": "BLOQUEADO",
    }
    _write(os.path.join(out_dir, "correcciones-summary.json"), results)
    if args.emit_evidence:
        os.makedirs(evidence_dir, exist_ok=True)
        written = []
        for name in os.listdir(out_dir):
            if name.endswith(".json"):
                shutil.copyfile(os.path.join(out_dir, name), os.path.join(evidence_dir, name))
                written.append(name)
        hashes = {}
        for name in sorted(os.listdir(out_dir)):
            if name.endswith(".json"):
                path = os.path.join(out_dir, name)
                h = hashlib.sha256(open(path, "rb").read()).hexdigest()
                hashes[name] = {"sha256": h, "path": os.path.join(evidence_dir, name)}
        _write(os.path.join(out_dir, "hashes.json"),
               {"schema": "josvision.rt-corrections-hashes/1", "date": _now(),
                "out_dir": out_dir, "files": hashes})
        _write(os.path.join(evidence_dir, "hashes.json"),
               {"schema": "josvision.rt-corrections-hashes/1", "date": _now(),
                "out_dir": out_dir, "files": hashes})
        print(f"[cor] evidencia escrita: {len(written)} ficheros en {evidence_dir}")
    vals = [v.get("result") for v in outcomes.values()]
    if any(v == "FAIL" for v in vals):
        return 1
    if any(v == "BLOCKED" for v in vals):
        return 3
    if any(v == "PASS_PARCIAL" for v in vals):
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
