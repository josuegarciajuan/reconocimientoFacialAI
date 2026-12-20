"""RF V4.2/Q04 — persistencia mínima global del disparo temprano y métricas."""
from __future__ import annotations

import numpy as np

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class MotionSeq:
    """Detector de movimiento con secuencia programada de salidas (motion, hay)."""

    def __init__(self, seq):
        self.seq = list(seq)
        self.i = 0
        self.calls = 0
        self.last_bbox_norm = (0.1, 0.1, 0.3, 0.3)

    def process(self, frame):
        self.calls += 1
        if self.i < len(self.seq):
            val = self.seq[self.i]
            self.i += 1
            return val
        return (0, False)


def _worker(clock, seq, min_frames=2):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = MotionSeq(seq)
    emitted = []
    w = CameraWorker(
        local_id=1, camera_id="16", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=lambda e: None,
        motion_detector=motion, encoder=lambda f: b"j",
        resize=lambda f: f, quality_fn=lambda f: 0.0, clock=clock)
    w.motion_early_min_frames = min_frames
    w.early_motion_trigger = True
    return w, motion, emitted


def _frame():
    return np.zeros((8, 8, 3), dtype=np.uint8)


def test_pico_aislado_no_abre_evento_con_min_frames_2():
    clock = Clock()
    # un solo motion==1 aislado y luego 0s
    w, motion, _ = _worker(clock, [(1, False), (0, False), (0, False)])
    w.process_frame(_frame(), ts=1000.0)
    assert w.event_open is False
    w.process_frame(_frame(), ts=1000.1)
    assert w.event_open is False


def test_dos_frames_consecutivos_abren_evento():
    clock = Clock()
    w, motion, _ = _worker(clock, [(1, False), (1, False)])
    w.process_frame(_frame(), ts=1000.0)
    assert w.event_open is False
    w.process_frame(_frame(), ts=1000.1)
    assert w.event_open is True


def test_min_frames_1_conserva_disparo_inmediato():
    clock = Clock()
    w, motion, _ = _worker(clock, [(1, False)], min_frames=1)
    w.process_frame(_frame(), ts=1000.0)
    assert w.event_open is True


def test_hay_porcentaje_sigue_disparando_sin_racha():
    clock = Clock()
    w, motion, _ = _worker(clock, [(1, True)], min_frames=2)
    w.process_frame(_frame(), ts=1000.0)
    assert w.event_open is True


def test_metricas_candidatos_y_roi_en_adaptive_stats():
    clock = Clock()
    # hay=True abre evento y emite candidato (roi 0.2x0.2 = 0.04)
    w, motion, emitted = _worker(clock, [(1, True), (1, True), (1, True)],
                                 min_frames=2)
    for i in range(3):
        clock.t = 1000.0 + i * 0.5
        w.process_frame(_frame(), ts=clock.t)
    st = w.adaptive_stats()
    assert st["candidates_emitidos"] >= 1
    assert st["candidates_emitidos"] == len(emitted)
    assert st["motion_racha"] >= 1
    assert st["roi_area_media"] is not None
    assert abs(st["roi_area_media"] - 0.04) < 1e-6
