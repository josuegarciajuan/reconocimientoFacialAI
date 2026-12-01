"""Tests de presupuesto (F0) y del grabador del banco — sin cámaras ni ffmpeg."""
from __future__ import annotations

import json
import os

import pytest

from motor.scripts.stream_budget import resumen_por_camara
from motor.scripts.stream_bench import build_bench


def test_resumen_redundancia_y_agregados():
    ev = [
        {"tipo": "video", "cam": "14", "frames": 100, "caras_detect": 10,
         "caras_guard": 4, "caras_borroso": 2, "caras_dedup": 4, "cruces": 1, "t": 0},
        {"tipo": "video", "cam": "14", "frames": 50, "caras_detect": 5,
         "caras_guard": 5, "t": 0},
        {"tipo": "video", "cam": "15", "frames": 20, "caras_detect": 0,
         "caras_guard": 0, "t": 0},
        {"tipo": "latencia", "cam": "14", "t": 0},
    ]
    r = resumen_por_camara(ev)
    assert r["14"]["videos"] == 2
    assert r["14"]["frames"] == 150
    assert r["14"]["dedup"] == 4
    assert r["14"]["redundancia"] == pytest.approx(0.4)
    assert r["15"]["redundancia"] == 0.0
    assert "latencia" not in r


def test_resumen_filtra_por_ventana_temporal():
    ev = [
        {"tipo": "video", "cam": "14", "frames": 10, "caras_detect": 1, "t": 1},
        {"tipo": "video", "cam": "14", "frames": 10, "caras_detect": 1, "t": 10 ** 10},
    ]
    r = resumen_por_camara(ev, desde_horas=1)
    assert r["14"]["videos"] == 1


def test_load_camaras_desde_json(tmp_path):
    p = tmp_path / "cams.json"
    p.write_text(json.dumps([{"cam": "14", "url": "rtsp://x", "etiqueta": "entrada"}]))
    cams = build_bench.load_camaras(str(p))
    assert cams[0]["cam"] == "14"


def test_load_camaras_desde_casa_sin_ws(monkeypatch):
    monkeypatch.setattr(build_bench, "_ws", lambda *a: "")
    assert build_bench.load_camaras(None) == []


def test_load_camaras_desde_casa_json(monkeypatch):
    payload = json.dumps([{"id": 14, "nombre": "Entrada",
                           "url_conexion": "rtsp://u:p@host/cam"}])
    monkeypatch.setattr(build_bench, "_ws", lambda *a: payload)
    cams = build_bench.load_camaras(None)
    assert cams and cams[0]["cam"] == "14"
    assert cams[0]["url"] == "rtsp://u:p@host/cam"


def test_grabar_falla_sin_ffmpeg_disponible(tmp_path, monkeypatch):
    monkeypatch.setattr(build_bench.subprocess, "run",
                        lambda *a, **kw: type("R", (), {"returncode": 1, "stderr": "boom"})())
    assert build_bench.grabar("rtsp://x", str(tmp_path / "a.mp4"), 1) is False


def test_grabar_ok_crea_fichero(tmp_path, monkeypatch):
    dest = tmp_path / "a.mp4"

    def fake_run(cmd, **kw):
        dest.write_bytes(b"x" * 20000)
        return type("R", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr(build_bench.subprocess, "run", fake_run)
    assert build_bench.grabar("rtsp://x", str(dest), 1) is True
