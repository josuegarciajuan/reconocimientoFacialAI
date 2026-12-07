"""Tests de ``audit/embudo_pases.py`` con datos sintéticos (sin cámara).

Cubren la lectura tolerante de status/ledger/sidecars, el cálculo por cámara,
la caída a los sidecars cuando falta el status y la degradación sin ficheros.
"""
from __future__ import annotations

import json
import os

from motor.audit import embudo_pases as ep


def _escribir(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(data, str):
            fh.write(data)
        else:
            json.dump(data, fh, ensure_ascii=False)


def _escenario(tmp_path) -> str:
    ruta = str(tmp_path)
    _escribir(os.path.join(ruta, "motor", "logs", "stream_status.json"), {
        "mode": "authority",
        "generation": "g1",
        "elapsed_s": 100.0,
        "cameras": [
            {"camera_id": "17", "frames": 800, "events": 10},
            {"camera_id": "18", "frames": 900, "events": 5},
        ],
        "candidates": {"accepted": 50, "duplicates": 2, "full": 1, "shed": 7},
        "events": {"total": 15, "kept_evidence": 6},
        "inference": {
            "faces": 20,
            "matches": 1, "provisional": 1, "reinforced": 1,
            "deferred": 4, "discarded": 2,
            "identity": {
                "defer_reasons": {"gray_pending": 3, "accumulating": 1},
                "discard_reasons": {"low_faceness": 2},
            },
        },
    })
    ledger = [
        {"event_id": "e1", "camera_id": "17", "verdict": "match",
         "reason": "match_secure", "face_side": 50.0, "det_score": 0.9},
        {"event_id": "e2", "camera_id": "17", "verdict": "provisional",
         "reason": "new_birth", "face_side": 42.0, "det_score": 0.8},
        {"event_id": "e2", "camera_id": "17", "verdict": "reinforce",
         "reason": "session_match", "face_side": 44.0, "det_score": 0.85},
        {"event_id": "e3", "camera_id": "18", "verdict": "match",
         "reason": "match_secure", "face_side": 60.0, "det_score": 0.95},
    ]
    _escribir(os.path.join(ruta, "motor", "stream_published", "1.jsonl"),
              "\n".join(json.dumps(x) for x in ledger) + "\n")
    for cam, clip, meta in [
        ("17", "e1", {"event_id": "e1", "camera_id": "17",
                      "reasons": ["motion", "face"]}),
        ("17", "e2", {"event_id": "e2", "camera_id": "17",
                      "reasons": ["face"]}),
        ("18", "e3", {"event_id": "e3", "camera_id": "18",
                      "reasons": ["motion"]}),
        ("18", "e4", {"event_id": "e4", "camera_id": "18",
                      "reasons": ["face"]}),
    ]:
        _escribir(os.path.join(ruta, "motor", "stream_clips", "1", cam,
                               f"{clip}.json"), meta)
    return ruta


def test_cargar_fuentes_y_embudo_por_camara(tmp_path):
    ruta = _escenario(tmp_path)
    status = ep.cargar_status(ruta)
    ledger = ep.cargar_ledger(ruta, "1")
    sidecars = ep.cargar_sidecars(ruta, "1")
    assert len(ledger) == 4
    assert len(sidecars) == 4

    rep = ep.construir_embudo(status, ledger, sidecars, "1")
    cams = {c["camera_id"]: c for c in rep["camaras"]}
    assert set(cams) == {"17", "18"}

    c17 = cams["17"]
    assert c17["eventos_movimiento"] == 10
    assert c17["eventos_con_cara"] == 2
    assert c17["caras_decididas"] == 3
    assert c17["acciones"] == {"match": 1, "provisional": 1, "reinforce": 1,
                               "defer": 0, "discard": 0}
    assert c17["eventos_publicados"] == 2
    assert c17["recall_publicado"] == 1.0
    assert c17["motivos"]["match:match_secure"] == 1

    c18 = cams["18"]
    assert c18["eventos_con_cara"] == 1
    assert c18["eventos_publicados"] == 1

    assert rep["total"]["eventos_con_cara"] == 3
    assert rep["total"]["eventos_publicados"] == 3
    assert rep["total"]["recall_publicado"] == 1.0
    assert rep["global"]["candidatos"]["shed"] == 7
    assert rep["global"]["defer_reasons"] == {"gray_pending": 3,
                                              "accumulating": 1}


def test_sin_status_usa_eventos_de_sidecars(tmp_path):
    ruta = str(tmp_path)
    sidecars = [
        {"event_id": "a", "camera_id": "9", "reasons": ["face"]},
        {"event_id": "b", "camera_id": "9", "reasons": []},
        {"event_id": "c", "camera_id": "9", "reasons": ["face"]},
    ]
    rep = ep.construir_embudo({}, [], sidecars, "1")
    fila = rep["camaras"][0]
    assert fila["camera_id"] == "9"
    assert fila["eventos_movimiento"] == 3
    assert fila["eventos_con_cara"] == 2
    assert fila["eventos_publicados"] == 0
    assert fila["recall_publicado"] == 0.0


def test_sin_ficheros_degrada_sin_excepcion(tmp_path):
    ruta = str(tmp_path)
    rep = ep.construir_embudo(ep.cargar_status(ruta), ep.cargar_ledger(ruta, "1"),
                              ep.cargar_sidecars(ruta, "1"), "1")
    assert rep["camaras"] == []
    assert rep["total"]["eventos_con_cara"] == 0
    assert rep["total"]["recall_publicado"] is None


def test_lineas_corruptas_se_ignoran(tmp_path):
    ruta = str(tmp_path)
    _escribir(os.path.join(ruta, "motor", "stream_published", "1.jsonl"),
              '{"event_id":"ok","camera_id":"3","verdict":"match","reason":"x"}\n'
              "{no es json}\n"
              '["lista", "no", "dict"]\n')
    ledger = ep.cargar_ledger(ruta, "1")
    assert len(ledger) == 1
    assert ledger[0]["event_id"] == "ok"


def test_main_json(tmp_path, capsys):
    ruta = _escenario(tmp_path)
    assert ep.main(["--ruta", ruta, "--local-id", "1", "--json"]) == 0
    salida = json.loads(capsys.readouterr().out)
    assert salida["total"]["eventos_con_cara"] == 3
    assert len(salida["camaras"]) == 2


def test_main_texto_incluye_tabla(tmp_path, capsys):
    ruta = _escenario(tmp_path)
    assert ep.main(["--ruta", ruta, "--local-id", "1"]) == 0
    out = capsys.readouterr().out
    assert "Embudo del stream" in out
    assert "Cámara" in out
    assert "shed(backpressure)=7" in out
