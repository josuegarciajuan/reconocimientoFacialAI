#!/usr/bin/env python3
"""RF V4.10 — Verificador ESTRICTO de aceptación (solo lectura).

Estados: PASS / FAIL / INSUFFICIENT_EVIDENCE / BLOCKED.
Códigos de salida: PASS=0, FAIL=1, INSUFFICIENT=2, BLOCKED=3.
``INSUFFICIENT_EVIDENCE`` NO es éxito en una puerta de aceptación y produce una
salida no exitosa distinguible (2), nunca 0.

Reglas duras (AC15 / defecto J del informe):
- Exige los tres entornos (ojos, rf-oficina, rf-viavalentia) y los tres con el
  SHA esperado (si no se aporta SHA esperado -> INSUFFICIENT, no PASS).
- Rechaza status obsoleto (frescura).
- Rechaza cámaras operativas sin fuente/fuente sin histórico útil (no basta
  ``taps > 0``: el caso "45 cámaras, 1 tap" falla).
- Rechaza una cámara DEGRADED / SOURCE_UNAVAILABLE aunque hubiera
  decodificaciones antiguas.
- Embudo: exige detector realmente ejecutado y caras detectadas; exige consumo
  y evaluación biométrica de los candidatos (no basta construirlos); exige
  confirmación positiva como evidencia de identidad/persistencia.
- Contabilidad por cohorte: solicitudes únicas == pendientes + terminales
  explicados; no cuenta extensiones como pases nuevos.
- Comprueba los requisitos obligatorios de ``acceptance-contract.json`` /
  ``requirements.json`` y NO se cree la autodeclaración PRODUCTION_VERIFIED:
  un requisito solo UNIT_VERIFIED para una propiedad integral -> INSUFFICIENT.
- Un conjunto vacío nunca es PASS.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time

PASS = "PASS"
FAIL = "FAIL"
INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
BLOCKED = "BLOCKED"

_EXIT_CODE = {PASS: 0, FAIL: 1, INSUFFICIENT: 2, BLOCKED: 3}

# Requisitos obligatorios por defecto (si no hay contrato en run_dir).
_DEFAULT_REQUIRED = [f"AC{i:02d}" for i in range(1, 16)]

# Pruebas esenciales que deben existir en el repo (no confiar solo en JSON).
_ESSENTIAL_TESTS = (
    "motor/tests/test_v410_hq_detector.py",
    "motor/tests/test_v410_hq_provenance.py",
    "motor/tests/test_v410_hq_sources.py",
    "motor/tests/test_v410_hq_windows.py",
    "motor/tests/test_v410_identity_integrity.py",
    "motor/tests/test_v410_hq_confirm_worker.py",
    "motor/tests/test_v410_ac_cierre.py",
    "motor/tests/test_v410_sensibilidad.py",
    "motor/tests/test_v410_verificador.py",
    "motor/tests/test_v410_ledger_fsm.py",
    "motor/tests/test_v410_productive_paths.py",
    "motor/tests/test_v410_presence_hq.py",
    "tests/photo_evidence_ingest_ac10_test.php",
)

# Tolerancia para solicitudes en vuelo (dequeued pero aún resolviéndose).
_UNEXPLAINED_TOL = 1


def _now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _load_status(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _status_ts(path: str, status: dict) -> float | None:
    ts = status.get("ts")
    if ts is None:
        ts = (status.get("status_sample") or {}).get("ended_at")
    if ts is None:
        try:
            ts = os.path.getmtime(path)
        except OSError:
            return None
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def _check_entorno(path: str, status: dict | None, *, now: float,
                   expected_sha: str | None, max_age_s: float) -> dict:
    checks: list[dict] = []

    def add(cid, result, detail):
        checks.append({"id": cid, "result": result, "detail": detail})

    if status is None:
        add("status_file", BLOCKED, f"status ilegible: {path}")
        return {"entorno": path, "sha": None, "generation": None,
                "checks": checks}

    sha = status.get("sha")
    gen = status.get("generation")
    hq = status.get("hq_history") or {}
    counters = hq.get("counters") or {}
    pc = hq.get("por_camara") or {}
    salud = hq.get("salud_por_camara") or {}
    js = hq.get("jpeg_sources") or {}
    inf = status.get("inference") or {}
    hq_assist = inf.get("hq_assist") or {}

    # 1) versión + frescura
    add("version_present", PASS if sha and gen else FAIL,
        f"sha={sha} gen={gen}")
    if expected_sha is None:
        add("sha_esperado", INSUFFICIENT, "no se aportó SHA esperado")
    elif str(sha) == str(expected_sha):
        add("sha_esperado", PASS, f"sha={sha}")
    else:
        add("sha_esperado", FAIL, f"sha={sha} != esperado={expected_sha}")
    ts = _status_ts(path, status)
    if ts is None:
        add("frescura", INSUFFICIENT, "status sin timestamp")
    else:
        age = now - ts
        if age > max_age_s:
            add("frescura", FAIL, f"status obsoleto age_s={age:.0f}")
        elif age < -max_age_s:
            add("frescura", FAIL, f"timestamp futuro age_s={age:.0f}")
        else:
            add("frescura", PASS, f"age_s={age:.0f}")

    # 2) servicio HQ histórico habilitado
    add("hq_history_enabled", PASS if hq.get("enabled") else FAIL,
        f"enabled={hq.get('enabled')}")

    # 3) inventario de cámaras: todas con fuente histórica real
    cams = sorted(set(pc.keys()) | set(salud.keys()))
    camaras = _int(hq.get("camaras")) or len(cams)
    sin_fuente = []
    degradadas = []
    calentando = []
    sin_historico = []
    for cid in cams:
        st = pc.get(cid) or {}
        kind = st.get("source_kind")
        sin_tap = bool(st.get("sin_tap"))
        s = str(salud.get(cid) or "")
        # Salud declarada: DEGRADED/SOURCE_UNAVAILABLE se cuentan SIEMPRE
        # (aunque además falte el tap): una cámara que falla no es PASS.
        if s == "DEGRADED":
            degradadas.append(cid)
        elif s == "SOURCE_UNAVAILABLE":
            sin_fuente.append(cid)
        elif s == "WARMING":
            calentando.append(cid)
        has_src = (
            (kind == "native_jpeg" and str(cid) in js)
            or (kind == "compressed_rtsp" and not sin_tap)
            or (str(cid) in js)
        )
        if not has_src:
            if cid not in sin_fuente:
                sin_fuente.append(cid)
            continue
        if s in ("DEGRADED", "SOURCE_UNAVAILABLE"):
            continue
        # histórico útil: paquetes/entradas reales
        pkts = _int(st.get("paquetes"))
        if str(cid) in js:
            pkts = max(pkts, _int((js.get(cid) or {}).get("entries")))
        if pkts <= 0 and s not in ("WARMING",):
            sin_historico.append(cid)

    if not cams:
        add("camaras_descubiertas", FAIL, "conjunto vacío de cámaras")
        add("fuentes_historicas_por_camara", FAIL, "sin cámaras")
    else:
        add("camaras_descubiertas", PASS, f"camaras={len(cams)}")
        add("fuentes_historicas_por_camara",
            PASS if not sin_fuente else FAIL,
            f"sin_fuente={len(sin_fuente)}/{len(cams)} "
            f"({sin_fuente[:5]})")
    add("camaras_degradadas", PASS if not degradadas else FAIL,
        f"degradadas={degradadas[:5]} tam={len(degradadas)}")
    add("camaras_con_historico_util",
        PASS if (cams and not sin_historico and not calentando)
        else (INSUFFICIENT if (calentando or sin_historico) else FAIL),
        f"sin_historico={sin_historico[:5]} calentando={calentando[:5]}")

    # 4) detector REAL ejecutado
    dec = _int(counters.get("hq_frames_decoded"))
    calls = _int(counters.get("hq_detector_calls"))
    ok_faces = _int(counters.get("hq_detector_ok_faces"))
    if dec <= 0:
        add("detector_ejecutado", INSUFFICIENT,
            "sin frames decodificados en la ventana")
    elif calls <= 0:
        add("detector_ejecutado", FAIL,
            f"frames_decoded={dec} detector_calls={calls}")
    elif ok_faces <= 0:
        add("detector_ejecutado", INSUFFICIENT,
            f"calls={calls} sin caras válidas")
    else:
        add("detector_ejecutado", PASS,
            f"frames={dec} calls={calls} ok_faces={ok_faces}")
    errs = _int(counters.get("hq_detector_errors"))
    add("errores_detector_visibles", PASS,
        f"errors={errs} ok_empty={_int(counters.get('hq_detector_ok_empty'))}")

    # 5) embudo: candidatos consumidos, evaluación y confirmación
    reqs = _int(counters.get("hq_pass_requests"))
    delivered = _int(counters.get("hq_candidates_delivered"))
    runner_del = hq.get("delivered") or {}
    accepted = _int(runner_del.get("accepted"))
    assist_req = _int(hq_assist.get("requests"))
    confirmed = (_int(hq_assist.get("confirmed"))
                 + _int(hq_assist.get("direct_confirmed")))
    sel_failed = _int(hq_assist.get("selection_failed"))
    if reqs <= 0:
        add("solicitudes_pase", INSUFFICIENT,
            "sin solicitudes de pase en la ventana (conjunto vacío)")
    else:
        add("solicitudes_pase", PASS, f"pass_requests={reqs}")
    if delivered <= 0:
        add("candidatos_construidos", INSUFFICIENT,
            f"pass_requests={reqs} delivered={delivered}")
    else:
        add("candidatos_construidos", PASS, f"delivered={delivered}")
    # Consumo real por el worker (no basta construir el candidato).
    if delivered <= 0:
        add("candidato_consumido", INSUFFICIENT,
            "sin candidatos que consumir")
    elif (accepted > 0 or assist_req > 0
          or _int(inf.get("hq_faces")) > 0):
        add("candidato_consumido", PASS,
            f"accepted={accepted} assist_req={assist_req} "
            f"hq_faces={_int(inf.get('hq_faces'))} "
            f"selection_failed={sel_failed}")
    else:
        add("candidato_consumido", INSUFFICIENT,
            f"delivered={delivered} sin consumo/accepted")
    # AC10/AC14: contadores globales positivos no acreditan que confirmación,
    # ledger, PHP/BD y readback pertenezcan al MISMO recorrido. Sólo pasa un
    # recibo correlacionado, completo y de la generación observada.
    receipts = inf.get("hq_e2e_receipts") or []
    required_receipt = (
        "correlation_id", "request_id", "generation", "confirmed",
        "ledger_applied", "jpeg_published", "sidecar_published",
        "php_ingested", "db_row", "readback_ok", "sha256",
    )
    valid_receipts = []
    for receipt in receipts if isinstance(receipts, list) else []:
        if not isinstance(receipt, dict):
            continue
        if str(receipt.get("generation") or "") != str(gen or ""):
            continue
        if not all(receipt.get(k) not in (None, "", False, 0)
                   for k in required_receipt):
            continue
        valid_receipts.append(receipt)
    # Evaluación biométrica REAL: intento HQ clásico o recibo correlacionado
    # de un recorrido histórico confirmado (fallback normal sin sesión previa).
    if assist_req > 0 or valid_receipts:
        add("evaluacion_biometrica", PASS,
            f"assist_requests={assist_req} "
            f"recibos_correlacionados={len(valid_receipts)}")
    elif delivered > 0:
        add("evaluacion_biometrica", INSUFFICIENT,
            "candidatos sin evaluación biométrica")
    else:
        add("evaluacion_biometrica", INSUFFICIENT, "sin evidencia")
    # Confirmación positiva + persistencia final.
    if confirmed > 0 or valid_receipts:
        add("confirmacion_positiva", PASS,
            f"confirmed={confirmed} "
            f"recibos_correlacionados={len(valid_receipts)}")
    else:
        add("confirmacion_positiva", INSUFFICIENT,
            f"sin confirmación positiva (confirmed=0, rejected="
            f"{_int(hq_assist.get('rejected'))})")
    ev_ok = _int((inf.get("evidence_readback") or {}).get("ok"))
    spool_applied = _int((status.get("spool") or {}).get("applied"))
    if valid_receipts:
        add("persistencia_final", PASS,
            f"recibos_correlacionados={len(valid_receipts)} "
            f"confirmed={confirmed} readback_ok={ev_ok} "
            f"spool_applied={spool_applied}")
    else:
        add("persistencia_final", INSUFFICIENT,
            "sin recibo correlacionado completo de "
            "confirmacion+ledger+JPEG+sidecar+PHP+BD+readback "
            f"(confirmed={confirmed} readback_ok={ev_ok} "
            f"spool_applied={spool_applied})")

    # 6) contabilidad por cohorte: únicas == pendientes + terminales
    if hq.get("pending_work") is not None:
        pending = _int(hq.get("pending_work"))
    else:
        pending = (_int(hq.get("queue_depth"))
                   + _int(hq.get("pending_deferred")))
    wm = hq.get("window_missing") or {}
    # Los rechazos (rejected_*) SON terminales; solo el calentamiento de fuente
    # sigue pendiente. Se cuentan ambos lados para no dejar solicitudes sueltas.
    terminal_missing = sum(
        _int(v) for k, v in wm.items()
        if str(k) != "waiting_source_warmup")
    terminales = delivered + terminal_missing
    unexplained = reqs - (pending + terminales)
    if reqs <= 0:
        add("contabilidad_cohorte", INSUFFICIENT, "sin solicitudes")
    elif abs(unexplained) <= _UNEXPLAINED_TOL:
        add("contabilidad_cohorte", PASS,
            f"unicas={reqs} pend={pending} term={terminales} "
            f"unexplained={unexplained}")
    else:
        add("contabilidad_cohorte", INSUFFICIENT,
            f"unicas={reqs} pend={pending} term={terminales} "
            f"unexplained={unexplained}")

    return {"entorno": path, "sha": sha, "generation": gen,
            "checks": checks}


def _required_ids(run_dir: str) -> list[str]:
    """Requisitos obligatorios: el contrato manda; si no hay contrato,
    el conjunto canónico AC01..AC15 (nunca se deriva de requirements.json,
    porque borrar un requisito de ahí no debe hacer desaparecer la obligación)."""
    p = os.path.join(run_dir, "acceptance-contract.json")
    try:
        data = json.load(open(p, encoding="utf-8"))
        rows = data.get("requirements") or []
        ids = [str(r.get("id")) for r in rows if r.get("id")]
        if ids:
            return ids
    except (OSError, json.JSONDecodeError):
        pass
    return list(_DEFAULT_REQUIRED)


def _matriz_checks(run_dir: str, repo_root: str) -> list[dict]:
    out: list[dict] = []
    req_path = os.path.join(run_dir, "requirements.json")
    if not os.path.isfile(req_path):
        out.append({"id": "requirements_json", "result": INSUFFICIENT,
                    "detail": "ausente"})
        reqs = []
    else:
        try:
            data = json.load(open(req_path, encoding="utf-8"))
            reqs = data.get("requirements") or data.get("rows") or []
        except (OSError, json.JSONDecodeError):
            out.append({"id": "requirements_json", "result": FAIL,
                        "detail": "ilegible"})
            reqs = []

    by_id = {str(r.get("id")): str(r.get("estado") or "").upper()
             for r in reqs}
    required = _required_ids(run_dir)
    missing = [i for i in required if i not in by_id]
    out.append({"id": "requisitos_obligatorios",
                "result": FAIL if missing else PASS,
                "detail": f"faltan={missing}" if missing
                else f"presentes={len(required)}"})
    pending, unit_only = [], []
    for rid in required:
        est = by_id.get(rid, "")
        if est in ("PRODUCTION_VERIFIED", "INTEGRATION_VERIFIED"):
            continue
        if est == "UNIT_VERIFIED":
            # Propiedad integral acreditada solo con unitarias -> insuficiente.
            unit_only.append(rid)
        elif est:
            pending.append(f"{rid}:{est}")
        else:
            pending.append(f"{rid}:FALTA")
    out.append({"id": "requisitos_production",
                "result": PASS if not (pending or unit_only) else INSUFFICIENT,
                "detail": f"pendientes={pending} solo_unit={unit_only}"})

    # Pruebas esenciales presentes en el repo.
    missing_tests = [t for t in _ESSENTIAL_TESTS
                     if not os.path.isfile(os.path.join(repo_root, t))]
    out.append({"id": "pruebas_esenciales",
                "result": PASS if not missing_tests else INSUFFICIENT,
                "detail": f"faltan={missing_tests}" if missing_tests
                else f"presentes={len(_ESSENTIAL_TESTS)}"})
    return out


def _global(niveles: list[str]) -> str:
    if not niveles:
        return INSUFFICIENT
    if FAIL in niveles:
        return FAIL
    if BLOCKED in niveles:
        return BLOCKED
    if INSUFFICIENT in niveles:
        return INSUFFICIENT
    return PASS


def verificar(run_dir: str, status_paths: list[str], *,
              expected_sha: str | None = None,
              min_envs: int = 3,
              max_age_s: float = 900.0,
              now: float | None = None,
              repo_root: str | None = None) -> dict:
    now = float(time.time() if now is None else now)
    repo_root = repo_root or os.getcwd()
    entornos = [_check_entorno(p, _load_status(p), now=now,
                               expected_sha=expected_sha,
                               max_age_s=max_age_s)
                for p in status_paths]
    # Entornos: deben ser >= min_envs y con generaciones distintas.
    gens = [e.get("generation") for e in entornos
            if e.get("generation")]
    env_checks = [{
        "id": "tres_entornos",
        "result": PASS if len(entornos) >= min_envs else INSUFFICIENT,
        "detail": f"entornos={len(entornos)} min={min_envs}",
    }, {
        "id": "entornos_distintos",
        "result": PASS if len(set(gens)) == len(gens) else FAIL,
        "detail": f"generaciones_unicas={len(set(gens))}/{len(gens)}",
    }]
    matriz = _matriz_checks(run_dir, repo_root)
    all_checks = ([c for e in entornos for c in e["checks"]]
                  + env_checks + matriz)
    niveles = [c["result"] for c in all_checks]
    resultado = _global(niveles)
    return {
        "version": "RF V4.10",
        "ts_utc": _now_utc(),
        "comando": "python3 -m motor.audit.verificar_v410",
        "resultado": resultado,
        "exit_code": _EXIT_CODE[resultado],
        "sha_esperado": expected_sha,
        "entornos": entornos,
        "entornos_global": env_checks,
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
    ap = argparse.ArgumentParser(description="Verificador RF V4.10 (estricto)")
    ap.add_argument("--run-dir", default="/root/.opencode/rf-v410-run")
    ap.add_argument("--status", nargs="*", default=[
        "motor/logs/stream_status.json",
        "motor/logs/stream_status_oficina.json",
        "motor/logs/stream_status_viavalentia.json"])
    ap.add_argument("--expected-sha", default=None)
    ap.add_argument("--min-envs", type=int, default=3)
    ap.add_argument("--max-age-s", type=float, default=900.0)
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)
    res = verificar(args.run_dir, args.status,
                    expected_sha=args.expected_sha,
                    min_envs=args.min_envs,
                    max_age_s=args.max_age_s)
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
    # INSUFFICIENT_EVIDENCE NO es éxito: salida no exitosa distinguible (2).
    return _EXIT_CODE[res["resultado"]]


if __name__ == "__main__":
    sys.exit(main())
