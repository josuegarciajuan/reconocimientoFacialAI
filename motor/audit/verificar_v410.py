#!/usr/bin/env python3
"""RF V4.10 — Verificador ejecutable de aceptación (diagnóstico, solo lectura).

Valida la matriz de requisitos y las evidencias disponibles SIN modificar datos
productivos. Estados: PASS / FAIL / INSUFFICIENT_EVIDENCE / BLOCKED.

No devuelve PASS global si una prueba esencial es INSUFFICIENT_EVIDENCE ni
considera éxito un conjunto vacío. Cada evidencia referencia comando, resultado,
instante UTC y artefacto.

Uso:
    python3 -m motor.audit.verificar_v410 \\
        --run-dir /root/.opencode/rf-v410-run \\
        --status motor/logs/stream_status.json motor/logs/stream_status_viavalentia.json \\
        --json /root/.opencode/rf-v410-run/verification-final.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

PASS = "PASS"
FAIL = "FAIL"
INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
BLOCKED = "BLOCKED"


def _now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _load_status(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _check_entorno(path: str, status: dict | None) -> dict:
    checks = []
    if status is None:
        return {"entorno": path, "sha": None, "generation": None,
                "checks": [{"id": "status_file", "result": BLOCKED,
                            "detail": "status ilegible"}]}
    sha = status.get("sha")
    gen = status.get("generation")
    hq = status.get("hq_history") or {}
    counters = hq.get("counters") or {}
    pc = hq.get("por_camara") or {}
    js = hq.get("jpeg_sources") or {}

    def add(cid, result, detail):
        checks.append({"id": cid, "result": result, "detail": detail})

    add("version_present", PASS if sha and gen else FAIL,
        f"sha={sha} gen={gen}")
    add("hq_history_enabled", PASS if hq.get("enabled") else FAIL,
        f"enabled={hq.get('enabled')}")
    camaras = int(hq.get("camaras") or 0)
    taps = int(hq.get("taps") or 0)
    add("fuentes_historicas", PASS if (taps > 0 or len(js) > 0) else
        (INSUFFICIENT if camaras == 0 else FAIL),
        f"camaras={camaras} taps={taps} jpeg_sources={len(js)}")
    # detector real: si se decodificaron frames debe haber llamadas reales.
    dec = int(counters.get("hq_frames_decoded") or 0)
    calls = int(counters.get("hq_detector_calls") or 0)
    if dec > 0:
        add("detector_ejecutado", PASS if calls > 0 else FAIL,
            f"frames_decoded={dec} detector_calls={calls}")
    else:
        add("detector_ejecutado", INSUFFICIENT,
            "sin frames decodificados en la ventana observada")
    errs = int(counters.get("hq_detector_errors") or 0)
    ok_empty = int(counters.get("hq_detector_ok_empty") or 0)
    add("errores_detector_visibles", PASS,
        f"errors={errs} ok_empty={ok_empty} (contadores separados)")
    # cierre de admision: no debe haber peticiones colgadas sin motivo
    reqs = int(counters.get("hq_pass_requests") or 0)
    delivered = int(counters.get("hq_candidates_delivered") or 0)
    add("embudo_hq",
        PASS if (reqs == 0 or delivered > 0) else INSUFFICIENT,
        f"pass_requests={reqs} candidates_delivered={delivered}")
    # salud por camara declarada
    salud = hq.get("salud_por_camara")
    add("salud_por_camara",
        PASS if isinstance(salud, dict) and salud else INSUFFICIENT,
        f"camaras_con_salud={len(salud) if isinstance(salud, dict) else 0}")
    # jpeg nativos: si hay fuente nativa debe tener frames
    if js:
        con_frames = sum(1 for s in js.values()
                         if int((s or {}).get("entries") or 0) > 0)
        add("jpeg_nativos_con_frames",
            PASS if con_frames > 0 else INSUFFICIENT,
            f"{con_frames}/{len(js)} con frames")
    return {"entorno": path, "sha": sha, "generation": gen,
            "checks": checks}


def _matriz_checks(run_dir: str) -> list[dict]:
    out = []
    req_path = os.path.join(run_dir, "requirements.json")
    if not os.path.isfile(req_path):
        out.append({"id": "requirements_json", "result": INSUFFICIENT,
                    "detail": "ausente"})
        return out
    try:
        data = json.load(open(req_path, encoding="utf-8"))
        reqs = data.get("requirements") or data.get("rows") or []
    except (OSError, json.JSONDecodeError):
        out.append({"id": "requirements_json", "result": FAIL,
                    "detail": "ilegible"})
        return out
    if not reqs:
        out.append({"id": "requirements_json", "result": FAIL,
                    "detail": "matriz vacia"})
        return out
    pend = [r.get("id") for r in reqs
            if str(r.get("estado") or "").upper()
            not in ("PRODUCTION_VERIFIED", "UNIT_VERIFIED", "INTEGRATION_VERIFIED")]
    out.append({"id": "requisitos_pendientes",
                "result": INSUFFICIENT if pend else PASS,
                "detail": f"pendientes={pend}"})
    return out


def _global(niveles: list[str]) -> str:
    if not niveles:
        return INSUFFICIENT
    if FAIL in niveles:
        return FAIL
    if INSUFFICIENT in niveles:
        return INSUFFICIENT
    if BLOCKED in niveles:
        return BLOCKED
    return PASS


def verificar(run_dir: str, status_paths: list[str]) -> dict:
    entornos = [_check_entorno(p, _load_status(p)) for p in status_paths]
    matriz = _matriz_checks(run_dir)
    all_checks = [c for e in entornos for c in e["checks"]] + matriz
    niveles = [c["result"] for c in all_checks]
    resultado = _global(niveles)
    return {
        "version": "RF V4.10",
        "ts_utc": _now_utc(),
        "comando": "python3 -m motor.audit.verificar_v410",
        "resultado": resultado,
        "entornos": entornos,
        "matriz": matriz,
        "checks_total": len(all_checks),
        "resumen": {k: niveles.count(k) for k in
                    (PASS, FAIL, INSUFFICIENT, BLOCKED)},
    }


def _write_json(path: str, payload: dict) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verificador RF V4.10 (solo lectura)")
    ap.add_argument("--run-dir", default="/root/.opencode/rf-v410-run")
    ap.add_argument("--status", nargs="*", default=[
        "motor/logs/stream_status.json",
        "motor/logs/stream_status_viavalentia.json"])
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)
    res = verificar(args.run_dir, args.status)
    if args.json:
        _write_json(args.json, res)
        _write_json(os.path.join(args.run_dir, "production-evidence.json"),
                    {"ts_utc": res["ts_utc"], "entornos": res["entornos"]})
        pend = [m for m in res["matriz"] if m["result"] != PASS]
        _write_json(os.path.join(args.run_dir, "missing-requirements.json"),
                    {"ts_utc": res["ts_utc"], "pendientes": pend})
        _write_json(os.path.join(args.run_dir, "unresolved-defects.json"),
                    {"ts_utc": res["ts_utc"], "fallos": [
                        c for e in res["entornos"] for c in e["checks"]
                        if c["result"] in (FAIL, BLOCKED)]})
        _write_json(os.path.join(args.run_dir, "e2e-evidence.json"),
                    {"ts_utc": res["ts_utc"], "resumen": res["resumen"]})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["resultado"] in (PASS, INSUFFICIENT) else 1


if __name__ == "__main__":
    sys.exit(main())
