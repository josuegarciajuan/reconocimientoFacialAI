"""Regresión: las opciones de FFmpeg deben usar microsegundos en `timeout`.

El smoke en producción reveló que `timeout;5000` (milisegundos) hacía que
ninguna cámara abriera: FFmpeg interpreta ese campo en microsegundos.
"""
from __future__ import annotations

from tools.campania.recorder import capture_options


def test_timeout_en_microsegundos():
    opts = capture_options(5.0)
    assert "rtsp_transport;tcp" in opts
    assert "timeout;5000000" in opts


def test_timeout_fraccional():
    assert "timeout;2500000" in capture_options(2.5)
