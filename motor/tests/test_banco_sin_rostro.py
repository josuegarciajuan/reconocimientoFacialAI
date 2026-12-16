"""Exportacion del banco etiquetable (spec 50, Fase 0)."""
from __future__ import annotations

import csv
import json

from motor.audit.banco_sin_rostro import (
    escribir_csv, leer_por_motivo, resumen)


def _sidecar(path, **kw):
    data = {"estado": "sin_rostro", "camera_id": "17", "ts_ini": "2026-12-16",
            "foto_id": "19093", "mejor_lado_px": 20, "mejor_nitidez": 5000,
            "mejor_faceness": 22, "pose_mejor": "f", "reason": "small_face"}
    data.update(kw)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_exporta_solo_motivos_de_calidad(tmp_path):
    d = tmp_path / "motor" / "avist_sidecar" / "1"
    d.mkdir(parents=True)
    _sidecar(d / "10.json")
    _sidecar(d / "11.json", reason="low_sharpness")
    _sidecar(d / "12.json", reason="sin_cara")
    filas = leer_por_motivo(str(tmp_path), "1", limite=0)
    assert {f["avistamiento_id"] for f in filas} == {"10", "11"}
    assert filas[0]["etiqueta"] == "" and filas[0]["persona"] == ""
    assert resumen(filas) == {"small_face": 1, "low_sharpness": 1}


def test_escribe_csv_con_cabecera(tmp_path):
    d = tmp_path / "motor" / "avist_sidecar" / "1"
    d.mkdir(parents=True)
    _sidecar(d / "10.json")
    filas = leer_por_motivo(str(tmp_path), "1")
    out = tmp_path / "banco.csv"
    escribir_csv(filas, str(out))
    with open(out, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1 and rows[0]["motivo"] == "small_face"
