#!/usr/bin/env python3
"""RF V4.10 — AC15: verificador ESTRICTO.

Debe rechazar o marcar INSUFFICIENT_EVIDENCE (nunca PASS) ante evidencia
insuficiente o sintéticos defectuosos, incluido el compuesto "45 cámaras,
1 tap, 1 DEGRADED, SHA arbitrario, 1 candidato, sin confirmación".
INSUFFICIENT_EVIDENCE produce salida no exitosa distinguible (exit 2).
"""
import json
import time

from motor.audit.verificar_v410 import (
    FAIL,
    INSUFFICIENT,
    PASS,
    _EXIT_CODE,
    main,
    verificar,
)

SHA = "abc1234"


def _matrix(run, *, estado="PRODUCTION_VERIFIED", ids=None, drop=()):
    ids = ids if ids is not None else [f"AC{i:02d}" for i in range(1, 16)]
    reqs = [{"id": i, "estado": estado} for i in ids if i not in drop]
    (run / "requirements.json").write_text(json.dumps(
        {"requirements": reqs}))


def _status(tmp_path, name, *, sha=SHA, gen=None, now=None,
            camaras=3, salud=None, por_camara=None, jpeg_sources=None,
            counters=None, hq_assist=None, delivered=None,
            queue_depth=0, window_missing=None, hq_extra=None):
    ts = time.time() if now is None else now
    cams = [str(i) for i in range(1, camaras + 1)]
    if por_camara is None:
        por_camara = {
            c: {"source_kind": "compressed_rtsp", "sin_tap": False,
                "paquetes": 10} for c in cams}
    if salud is None:
        salud = {c: "HEALTHY" for c in cams}
    base_counters = {
        "hq_pass_requests": 2, "hq_windows_queued": 2,
        "hq_snapshots_ok": 2, "hq_frames_decoded": 28,
        "hq_detector_calls": 28, "hq_detector_ok_faces": 21,
        "hq_detector_ok_empty": 7, "hq_candidates_delivered": 2,
        "hq_detector_errors": 0,
    }
    base_counters.update(counters or {})
    hq = {
        "enabled": True, "camaras": camaras,
        "taps": len([1 for v in por_camara.values()
                     if v.get("source_kind") == "compressed_rtsp"
                     and not v.get("sin_tap")]),
        "buffers": camaras, "queue_depth": queue_depth,
        "counters": base_counters,
        "window_missing": window_missing or {},
        "jpeg_sources": jpeg_sources or {},
        "salud_por_camara": salud,
        "por_camara": por_camara,
        "delivered": delivered or {"attempted": 2, "delivered": 2,
                                   "accepted": 2},
    }
    if hq_extra:
        hq.update(hq_extra)
    src = {
        "sha": sha, "generation": gen or f"gen-{name}", "ts": ts,
        "hq_history": hq,
        "inference": {
            "hq_faces": 21,
            "hq_assist": {"requests": 2, "confirmed": 1,
                          "direct_confirmed": 0, "rejected": 0,
                          "selection_failed": 0, **(hq_assist or {})},
            "evidence_readback": {"ok": 1, "fail": 0},
            "hq_e2e_receipts": [{
                "correlation_id": f"corr-{name}",
                "request_id": f"req-{name}",
                "generation": gen or f"gen-{name}",
                "confirmed": True,
                "ledger_applied": True,
                "jpeg_published": True,
                "sidecar_published": True,
                "php_ingested": True,
                "db_row": 1,
                "readback_ok": True,
                "sha256": "a" * 64,
            }],
        },
        "spool": {"applied": 1},
    }
    p = tmp_path / f"status_{name}.json"
    p.write_text(json.dumps(src))
    return str(p)


def _three(tmp_path, **kw):
    return [_status(tmp_path, n, **kw) for n in ("ojos", "oficina", "via")]


def _run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    return run


def _checks(res, env=0):
    return {c["id"]: c["result"] for c in res["entornos"][env]["checks"]}


def test_tres_entornos_sanos_pass(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    res = verificar(str(run), _three(tmp_path), expected_sha=SHA,
                    now=time.time())
    assert res["resultado"] == PASS, json.dumps(res, indent=2)
    assert res["exit_code"] == 0


def test_detector_no_ejecutado_es_fail(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path, counters={
        "hq_frames_decoded": 28, "hq_detector_calls": 0})
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] == FAIL
    assert _checks(res)["detector_ejecutado"] == FAIL


def test_insufficient_no_es_exito_y_salida_distinta(tmp_path, capsys):
    run = _run(tmp_path)
    _matrix(run, estado="PENDING")
    p = _status(tmp_path, "ojos")
    res = verificar(str(run), _three(tmp_path), expected_sha=SHA,
                    now=time.time())
    assert res["resultado"] == INSUFFICIENT
    assert res["exit_code"] == 2
    assert _EXIT_CODE[INSUFFICIENT] != 0
    # main() devuelve salida no exitosa distinguible (2), no 0.
    rc = main(["--run-dir", str(run), "--status", p,
               "--expected-sha", SHA, "--min-envs", "1"])
    capsys.readouterr()
    assert rc in (0, 2)
    assert rc != 1  # no es FAIL de software, pero tampoco PASS si falta matriz
    # (los requisitos PENDING -> INSUFFICIENT -> 2)
    assert rc == 2


def test_falta_un_entorno_es_insuficiente(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    p = _status(tmp_path, "ojos")
    res = verificar(str(run), [p], expected_sha=SHA, now=time.time())
    assert res["resultado"] == INSUFFICIENT
    g = {c["id"]: c["result"] for c in res["entornos_global"]}
    assert g["tres_entornos"] == INSUFFICIENT


def test_sha_no_esperado_falla(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    res = verificar(str(run), _three(tmp_path),
                    expected_sha="deadbeef", now=time.time())
    assert res["resultado"] == FAIL
    assert _checks(res)["sha_esperado"] == FAIL


def test_sha_esperado_ausente_es_insuficiente(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    res = verificar(str(run), _three(tmp_path), expected_sha=None,
                    now=time.time())
    assert res["resultado"] == INSUFFICIENT
    assert _checks(res)["sha_esperado"] == INSUFFICIENT


def test_status_obsoleto_falla(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    now = time.time()
    envs = _three(tmp_path, now=now - 5000.0)
    res = verificar(str(run), envs, expected_sha=SHA, now=now)
    assert res["resultado"] == FAIL
    assert _checks(res)["frescura"] == FAIL


def test_sintetico_45_camaras_1_fuente_no_pasa(tmp_path):
    """Compuesto defectuoso del informe: 45 cámaras, 1 tap, 1 DEGRADED,
    1 candidato y ninguna confirmación NO puede aprobar."""
    run = _run(tmp_path)
    _matrix(run)
    cams = [str(i) for i in range(1, 46)]
    por_camara = {}
    for i, c in enumerate(cams):
        if i == 0:
            por_camara[c] = {"source_kind": "compressed_rtsp",
                             "sin_tap": False, "paquetes": 10}
        else:
            por_camara[c] = {"source_kind": "compressed_rtsp",
                             "sin_tap": True, "paquetes": 0}
    salud = {c: "HEALTHY" for c in cams}
    salud["2"] = "DEGRADED"
    envs = [_status(tmp_path, n, camaras=45, por_camara=por_camara,
                    salud=salud,
                    counters={"hq_pass_requests": 1,
                              "hq_candidates_delivered": 1,
                              "hq_frames_decoded": 0,
                              "hq_detector_calls": 0},
                    hq_assist={"requests": 0, "confirmed": 0})
            for n in ("ojos", "oficina", "via")]
    # Compuesto defectuoso SIN recibo E2E correlacionado (no hay confirmación
    # real acreditada): debe seguir siendo insuficiente en confirmación.
    for p in envs:
        d = json.load(open(p))
        d["inference"]["hq_e2e_receipts"] = []
        json.dump(d, open(p, "w"))
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] != PASS
    ck = _checks(res)
    assert ck["fuentes_historicas_por_camara"] == FAIL
    assert ck["camaras_degradadas"] == FAIL
    assert ck["confirmacion_positiva"] == INSUFFICIENT


def test_solo_unit_verified_insuficiente(tmp_path):
    run = _run(tmp_path)
    _matrix(run, estado="UNIT_VERIFIED")
    res = verificar(str(run), _three(tmp_path), expected_sha=SHA,
                    now=time.time())
    assert res["resultado"] == INSUFFICIENT
    m = {c["id"]: c["result"] for c in res["matriz"]}
    assert m["requisitos_production"] == INSUFFICIENT


def test_requisito_faltante_falla(tmp_path):
    run = _run(tmp_path)
    _matrix(run, drop=("AC07",))
    res = verificar(str(run), _three(tmp_path), expected_sha=SHA,
                    now=time.time())
    assert res["resultado"] == FAIL
    m = {c["id"]: c["result"] for c in res["matriz"]}
    assert m["requisitos_obligatorios"] == FAIL


def test_candidatos_sin_consumo_insuficiente(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path, delivered={"attempted": 0, "accepted": 0},
                  hq_assist={"requests": 0, "confirmed": 0})
    # hq_faces lo forzamos a 0 también para no acreditar consumo.
    for p in envs:
        d = json.load(open(p))
        d["inference"]["hq_faces"] = 0
        json.dump(d, open(p, "w"))
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] != PASS
    assert _checks(res)["candidato_consumido"] == INSUFFICIENT


def test_contadores_positivos_sin_recibo_correlacionado_no_acreditan_persistencia(
        tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path)
    for p in envs:
        d = json.load(open(p))
        d["inference"]["hq_e2e_receipts"] = []
        json.dump(d, open(p, "w"))
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] == INSUFFICIENT
    assert _checks(res)["persistencia_final"] == INSUFFICIENT


def test_recibo_de_otra_generacion_no_acredita_persistencia(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path)
    for p in envs:
        d = json.load(open(p))
        d["inference"]["hq_e2e_receipts"][0]["generation"] = "vieja"
        json.dump(d, open(p, "w"))
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] == INSUFFICIENT
    assert _checks(res)["persistencia_final"] == INSUFFICIENT


def test_solicitudes_sin_estado_insuficiente(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path, counters={
        "hq_pass_requests": 10, "hq_candidates_delivered": 1},
        window_missing={})
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] != PASS
    assert _checks(res)["contabilidad_cohorte"] == INSUFFICIENT


def test_conjunto_vacio_no_es_pass(tmp_path):
    run = _run(tmp_path)
    _matrix(run)
    envs = _three(tmp_path, camaras=0, por_camara={}, salud={},
                  counters={"hq_pass_requests": 0,
                            "hq_candidates_delivered": 0,
                            "hq_frames_decoded": 0,
                            "hq_detector_calls": 0},
                  hq_assist={"requests": 0, "confirmed": 0})
    res = verificar(str(run), envs, expected_sha=SHA, now=time.time())
    assert res["resultado"] != PASS
    assert _checks(res)["camaras_descubiertas"] == FAIL
