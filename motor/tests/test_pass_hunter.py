"""Tests del cazador de pasos (sin cámara, sin ffmpeg real)."""
from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.scripts.stream_bench import pass_hunter  # noqa: E402


class FakeCapture:
    def __init__(self, moving=True):
        self.i = 0
        self.moving = moving

    def isOpened(self):
        return True

    def set(self, *_a):
        return True

    def read(self):
        self.i += 1
        img = np.full((240, 320, 3), 30, np.uint8)
        if self.moving and self.i % 3:
            img[60:160, 60:160] = 220
        return True, img

    def release(self):
        return None


class FakeProc:
    def __init__(self, cmd, **_kw):
        self.cmd = cmd
        self.rc = 0
        self.args = cmd

    def poll(self):
        return self.rc


def _cam(cam="16"):
    return {"cam": cam, "url_conexion": "rtsp://x", "fps": 12, "sensibilidad": 1,
            "segundos_analizar": 1, "porcentaje_mov": 20, "dontCare": 5,
            "redimesionframe": 100, "threshold": 10, "blur": 5, "dilate": 1}


def test_hunter_lanza_captura_con_movimiento(monkeypatch, tmp_path):
    eventos = []
    monkeypatch.setattr(cv2, "VideoCapture", lambda url: FakeCapture(moving=True))
    monkeypatch.setattr(pass_hunter.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(pass_hunter, "disco_libre_gb", lambda p: 100.0)
    # el fichero "capturado" debe existir y pesar > 100 KB al cerrar
    real_popen = FakeProc

    def popen(cmd, **kw):
        destino = cmd[-1]
        with open(destino, "wb") as fh:
            fh.write(b"x" * 200_000)
        return real_popen(cmd, **kw)

    monkeypatch.setattr(pass_hunter.subprocess, "Popen", popen)

    h = pass_hunter.CameraHunter(_cam(), str(tmp_path), eventos.append,
                                 hasta=time.time() + 2.0, clip_s=1, cooldown_s=0.1)
    h.sleep_s = 0.0
    h.max_clips = 2
    t = threading.Thread(target=h.run)
    t.start()
    t.join(timeout=10)
    evs = [e["ev"] for e in eventos]
    assert "captura" in evs, evs
    assert any(e["ev"] in ("guardado", "descartado") for e in eventos)
    assert h.clips >= 1


def test_hunter_respeta_tope_de_clips(monkeypatch, tmp_path):
    eventos = []
    monkeypatch.setattr(cv2, "VideoCapture", lambda url: FakeCapture(True))
    monkeypatch.setattr(pass_hunter, "disco_libre_gb", lambda p: 100.0)

    def popen(cmd, **kw):
        with open(cmd[-1], "wb") as fh:
            fh.write(b"x" * 200_000)
        return FakeProc(cmd)

    monkeypatch.setattr(pass_hunter.subprocess, "Popen", popen)
    h = pass_hunter.CameraHunter(_cam(), str(tmp_path), eventos.append,
                                 hasta=time.time() + 2.0, clip_s=1, cooldown_s=0.0,
                                 max_clips=1)
    h.sleep_s = 0.0
    h.run()
    assert h.clips <= 1
    assert any(e.get("motivo") == "tope_clips" for e in eventos)


def test_hunter_no_captura_si_disco_bajo(monkeypatch, tmp_path):
    eventos = []
    monkeypatch.setattr(cv2, "VideoCapture", lambda url: FakeCapture(True))
    monkeypatch.setattr(pass_hunter, "disco_libre_gb", lambda p: 1.0)
    h = pass_hunter.CameraHunter(_cam(), str(tmp_path), eventos.append,
                                 hasta=time.time() + 1.5, clip_s=1, cooldown_s=0.0)
    h.sleep_s = 0.0
    h.run()
    assert h.clips == 0
    assert any(e.get("motivo") == "disco_bajo" for e in eventos)


def test_descarta_fichero_vacio(monkeypatch, tmp_path):
    eventos = []
    h = pass_hunter.CameraHunter(_cam(), str(tmp_path), eventos.append,
                                 hasta=time.time() + 1, clip_s=1)
    destino = tmp_path / "x.mp4"
    destino.write_bytes(b"tiny")
    h.en_vuelo = FakeProc(["ffmpeg", str(destino)])
    h.en_vuelo_path = str(destino)
    h.clips = 1
    h._cerrar_en_vuelo()
    assert h.clips == 0
    assert not destino.exists()
    assert eventos[-1]["ev"] == "descartado"


def test_camaras_desde_casa_descarta_no_rtsp(monkeypatch):
    payload = json.dumps([{"cam": "14", "url_conexion": "rtsp://a"},
                          {"cam": "15", "url_conexion": ""}])
    monkeypatch.setattr(pass_hunter.subprocess, "run",
                        lambda *a, **kw: type("R", (), {"stdout": payload})())
    assert [c["cam"] for c in pass_hunter.camaras_desde_casa()] == ["14"]
    assert [c["cam"] for c in pass_hunter.camaras_desde_casa({"15"})] == []


def test_disco_libre_gb_con_directorio_inexistente(tmp_path):
    from motor.scripts.stream_bench.pass_hunter import disco_libre_gb

    assert disco_libre_gb(str(tmp_path / "no" / "existe" / "aun")) > 1.0
