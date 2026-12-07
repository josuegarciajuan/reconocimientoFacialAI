"""Tests de ``audit/medir_captura.py`` con datos sintéticos (sin journalctl).

El journal se prueba inyectando ``lineas_journal`` en ``construir_reporte`` y
llamando a ``contar_errores_decoder`` con líneas reales de libav.
"""
from __future__ import annotations

import json
import os

from motor.audit import medir_captura as mc


def _escribir(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)


def test_fps_por_camara_usa_elapsed_y_frames():
    status = {
        "elapsed_s": 100.0,
        "cameras": [
            {"camera_id": "17", "frames": 800, "reconnects": 2,
             "last_error": "timeout RTSP"},
            {"camera_id": "9", "frames": 950, "reconnects": 0},
        ],
    }
    filas = {f["camera_id"]: f for f in mc.fps_por_camara(status)}
    assert filas["17"]["frames"] == 800
    assert filas["17"]["fps_efectivo"] == 8.0
    assert filas["17"]["reconnects"] == 2
    assert filas["17"]["last_error"] == "timeout RTSP"
    assert filas["9"]["fps_efectivo"] == 9.5


def test_fps_sin_elapsed_es_none():
    status = {"cameras": [{"camera_id": "1", "frames": 10}]}
    assert mc.fps_por_camara(status)[0]["fps_efectivo"] is None


def test_contar_errores_decoder():
    lineas = [
        "[rtp @ 0x1] RTP: dropping old packet received too late",
        "rtp: lost frame",
        "[hevc @ 0x2] Could not find ref with POC 12",
        "[hevc @ 0x2] error while decoding MB 3 4",
        "[hevc @ 0x2] cu_qp_delta 5 out of range",
        "linea normal sin error",
    ]
    c = mc.contar_errores_decoder(lineas)
    assert c["lineas"] == 6
    assert c["rtp"] == 2
    assert c["could_not_find_ref"] == 1
    assert c["error_decoding"] == 1
    assert c["cu_qp"] == 1


def test_estadisticas_publicadas_mediana_y_p90():
    ledger = [
        {"face_side": 10, "det_score": 0.5, "pose": "frontal", "yaw": 0, "pitch": 5},
        {"face_side": 20, "det_score": 0.6, "pose": "frontal", "yaw": 10, "pitch": 6},
        {"face_side": 30, "det_score": 0.7, "pose": "perfil", "yaw": 60, "pitch": 7},
    ]
    est = mc.estadisticas_publicadas(ledger)
    assert est["publicaciones"] == 3
    assert est["face_side"] == {"n": 3, "mediana": 20.0, "p90": 30.0}
    assert est["det_score"] == {"n": 3, "mediana": 0.6, "p90": 0.7}
    assert est["pose"] == {"frontal": 2, "perfil": 1}
    assert est["yaw"]["mediana"] == 10.0


def test_estadisticas_vacias():
    est = mc.estadisticas_publicadas([])
    assert est["publicaciones"] == 0
    assert est["face_side"]["mediana"] is None


def test_reporte_completo_con_journal_inyectado(tmp_path):
    ruta = str(tmp_path)
    _escribir(os.path.join(ruta, "motor", "logs", "stream_status.json"), {
        "elapsed_s": 50.0,
        "cameras": [{"camera_id": "17", "frames": 400, "reconnects": 1}],
    })
    _escribir(os.path.join(ruta, "motor", "stream_published", "1.jsonl"),
              {"event_id": "e1", "face_side": 40, "det_score": 0.8,
               "pose": "frontal", "yaw": 5, "pitch": 3})
    # El ledger es jsonl: se reescribe como una línea.
    with open(os.path.join(ruta, "motor", "stream_published", "1.jsonl"),
              "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"event_id": "e1", "face_side": 40,
                             "det_score": 0.8, "pose": "frontal",
                             "yaw": 5, "pitch": 3}) + "\n")

    rep = mc.construir_reporte(
        ruta, "1", "-6h",
        lineas_journal=["[rtp] RTP: x", "[hevc] error while decoding MB"])
    assert rep["camaras"][0]["fps_efectivo"] == 8.0
    assert rep["decoder"]["rtp"] == 1
    assert rep["decoder"]["error_decoding"] == 1
    assert rep["publicadas"]["publicaciones"] == 1
    assert rep["publicadas"]["face_side"]["mediana"] == 40.0


def test_reporte_degrada_sin_ficheros(tmp_path):
    rep = mc.construir_reporte(str(tmp_path), "1", "-6h", lineas_journal=[])
    assert rep["camaras"] == []
    assert rep["decoder"]["lineas"] == 0
    assert rep["publicadas"]["publicaciones"] == 0


def test_leer_journal_tolera_fallos():
    def runner_falla(*_a, **_k):
        raise OSError("journalctl no disponible")

    assert mc.leer_journal("-1h", runner=runner_falla) == []

    class _R:
        returncode = 1
        stdout = ""

    assert mc.leer_journal("-1h", runner=lambda *_a, **_k: _R()) == []


def test_main_json(tmp_path, capsys):
    _escribir(os.path.join(str(tmp_path), "motor", "logs", "stream_status.json"),
              {"elapsed_s": 10.0, "cameras": [{"camera_id": "1", "frames": 50}]})
    assert mc.main(["--ruta", str(tmp_path), "--since", "-1h", "--json"]) == 0
    salida = json.loads(capsys.readouterr().out)
    assert salida["camaras"][0]["fps_efectivo"] == 5.0
