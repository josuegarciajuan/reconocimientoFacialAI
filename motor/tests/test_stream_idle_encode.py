"""El worker no codifica JPEG cuando no hay movimiento ni evento.

Cubre el ahorro de CPU de `CameraWorker.process_frame`: con 1080p/4MP, codificar
cada fotograma cuesta decenas de ms y a 10 fps x N cámaras hundía el ritmo real.
Sin movimiento y sin evento abierto no hay nada que conservar ni inferir.

Runner:
    motor/venv/bin/python -m pytest motor/tests/test_stream_idle_encode.py -q
"""
from __future__ import annotations

import numpy as np

from motor.core.candidate_selector import CandidateSelector
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker


class _Mov:
    """Detector de movimiento controlado por el test."""

    def __init__(self):
        self.hay = False

    def process(self, frame):
        return (1 if self.hay else 0), self.hay


class _Enc:
    def __init__(self):
        self.llamadas = 0

    def __call__(self, frame) -> bytes:
        self.llamadas += 1
        return b"jpeg"


def _worker(enc, mov):
    return CameraWorker(
        local_id=1, camera_id="22", url=None,
        buffer=StreamRingBuffer(max_seconds=10, max_bytes=10 * 1024 * 1024),
        selector=CandidateSelector(),
        on_candidate=lambda c: None,
        on_event_closed=lambda e: None,
        motion_detector=mov,
        encoder=enc,
        resize=lambda f: f,          # el resize no importa aquí
        clock=lambda: 1000.0,
    )


def _frame():
    return np.zeros((48, 64, 3), dtype=np.uint8)


def test_sin_movimiento_ni_evento_no_codifica():
    enc, mov = _Enc(), _Mov()
    w = _worker(enc, mov)
    for _ in range(5):
        w.process_frame(_frame(), ts=1000.0)
    assert enc.llamadas == 0
    assert w.frames == 5
    # El frame vacío entra en el búfer (size 0), sin coste de codificación.
    assert w.buffer.get(0) is not None


def test_con_movimiento_codifica_siempre():
    enc, mov = _Enc(), _Mov()
    mov.hay = True
    w = _worker(enc, mov)
    w.process_frame(_frame(), ts=1000.0)
    w.process_frame(_frame(), ts=1000.1)
    assert enc.llamadas >= 1
    assert w.buffer.get(0).jpeg == b"jpeg"
