"""Tests de las herramientas de auditoría del stream (sin cámara ni BD)."""
from __future__ import annotations

import json
import time

import numpy as np
import pytest

from motor.audit import inventario_stream as inv
from motor.audit import probar_rtsp as sonda


def _status(**kw):
    base = {
        "elapsed_s": 600.0,
        "cameras": [
            {
                "camera_id": "17", "local_id": 1, "fps": 12,
                "stream_profile": {"channel": "1", "subtype": "0"},
                "frames": 2400, "frame_age_s": 0.4, "reconnects": 2,
                "last_error": "", "capture_dropped": 300,
                "capture_lag_s": 0.05,
                "capture": {
                    "backend": "thread", "transport": "tcp", "codec": "H.265",
                    "width": 1920, "height": 1080, "source_fps": 6.0,
                    "decoded_fps_60s": 5.6, "processed_fps_60s": 2.1,
                    "decoder_threads": 1,
                    "reconnect_reasons": {"lectura RTSP vacía": 2},
                    "errors_by_category": {"hevc_missing_ref": 4},
                    "time_to_first_frame_s": 1.2, "connected_total_s": 590.0,
                    "frame_age_p95_s": 0.9, "lag_p95_s": 0.2,
                    "child_restart_count": 0,
                },
            },
        ],
    }
    base.update(kw)
    return base


def test_inventario_sin_api_no_expone_url(tmp_path, monkeypatch):
    monkeypatch.setattr(inv, "cargar_status", lambda ruta: _status())
    filas = inv.construir_inventario(str(tmp_path), with_camera_api=False)
    assert len(filas) == 1
    fila = filas[0]
    assert fila["camera_id"] == "17"
    assert fila["codec_efectivo"] == "H.265"
    assert fila["decoded_fps_60s"] == 5.6
    texto = json.dumps(filas, ensure_ascii=False)
    assert "rtsp://" not in texto and "url" not in texto.lower().replace(
        "url_publica", "")


def test_diagnostico_detecta_baja_decodificacion_y_errores():
    fila = {
        "frame_age_s": 0.4, "decoded_fps_60s": 2.0, "source_fps": 6.0,
        "processed_fps_60s": 0.8,
        "reconnect_reasons": {"lectura RTSP vacía": 3},
        "errors_by_category": {"hevc_missing_ref": 5, "hevc_split_nal": 1},
    }
    causas = "; ".join(inv.diagnostico(fila))
    assert "decodifica 2.0 de 6.0" in causas
    assert "procesa 0.8" in causas
    assert "lectura RTSP vacía" in causas
    assert "6 errores HEVC" in causas


def test_diagnostico_sin_datos_no_inventa():
    assert inv.diagnostico({}) == []


# ------------------------------------------------------------ sonda RTSP

class FakeCap:
    def __init__(self, frames, props=None, opened=True):
        self.frames = list(frames)
        self.props = props or {}
        self.opened = opened
        self.released = False

    def isOpened(self):  # noqa: N802
        return self.opened

    def read(self):
        time.sleep(0.005)
        if self.frames:
            return (True, self.frames.pop(0))
        return (False, None)

    def get(self, prop):
        return self.props.get(prop, 0)

    def release(self):
        self.released = True


def test_sondear_metadata_reporta_sin_url():
    import cv2

    props = {cv2.CAP_PROP_FRAME_WIDTH: 1920, cv2.CAP_PROP_FRAME_HEIGHT: 1080,
             cv2.CAP_PROP_FPS: 6.0}
    cap = FakeCap([np.zeros((4, 4, 3), np.uint8)], props=props)
    res = sonda.sondear_metadata("rtsp://u:p@h/s", opener=lambda u, om, rm: cap)
    assert res["abierto"] is True and res["primer_frame"] is True
    assert res["width"] == 1920 and res["height"] == 1080
    assert res["source_fps"] == 6.0
    assert "rtsp://" not in json.dumps(res)
    assert cap.released is True


def test_sondear_decode_resume_fps_y_huecos():
    frames = [np.zeros((4, 4, 3), np.uint8) for _ in range(60)]
    res = sonda.sondear_decode(
        "rtsp://u:p@h/s", segundos=0.6, opener=lambda u, om, rm: FakeCap(frames))
    assert res["frames"] > 0
    assert res["fps"] > 0
    assert "rtsp://" not in json.dumps(res)
    assert "errors_by_category" in res


def test_cli_no_imprime_url(monkeypatch, capsys):
    monkeypatch.setattr(sonda, "cargar_url",
                        lambda cam, ruta=".": "rtsp://user:secret@10.0.0.1/s")
    monkeypatch.setattr(sonda, "sondear_metadata", lambda url, **kw: {
        "abierto": True, "width": 1920, "height": 1080})
    assert sonda.main(["--cam", "17", "--json"]) == 0
    salida = capsys.readouterr().out
    assert "rtsp://" not in salida and "secret" not in salida
    assert json.loads(salida)["camera_id"] == "17"


def test_cli_sin_camara_devuelve_error(monkeypatch, capsys):
    monkeypatch.setattr(sonda, "cargar_url", lambda cam, ruta=".": "")
    assert sonda.main(["--cam", "99"]) == 2
    assert "sin URL" in capsys.readouterr().err


def test_lock_impide_sondas_concurrentes():
    primero = sonda._lock()
    try:
        if primero is None:
            pytest.skip("filelock no disponible")
        assert sonda._lock() is None
    finally:
        sonda._liberar(primero)
    segundo = sonda._lock()
    assert segundo is not None
    sonda._liberar(segundo)
