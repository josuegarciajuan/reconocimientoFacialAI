"""T04 (V4.3): movimiento en el proceso de captura y disparo equivalente.

Cubre:
- `_MotionChild` reproduce el mismo detector local y filtra la publicación
  (solo movimiento/keepalive no copia fotogramas a shm).
- `CameraWorker.process_frame(motion_info=...)` produce los mismos eventos y
  candidatos que el camino local con la misma secuencia de movimiento.
"""
from __future__ import annotations

import numpy as np

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.motion import MotionConfig, MotionDetector
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker
from motor.stream_capture_isolated import _MotionChild


class MotionSeq:
    def __init__(self, seq):
        self.seq = list(seq)
        self.i = 0
        self.last_bbox_norm = (0.1, 0.1, 0.3, 0.3)
        self.incipiente = False
        self.ultimo_motivo = "normal"
        self.ultimo_brusco = False
        self.contadores = {}

    def process(self, frame):
        if self.i < len(self.seq):
            val = self.seq[self.i]
            self.i += 1
            return val
        return (0, False)


def _worker(seq):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = MotionSeq(seq)
    emitted = []
    w = CameraWorker(
        local_id=1, camera_id="16", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=lambda e: None,
        motion_detector=motion, encoder=lambda f: b"j",
        resize=lambda f: f, quality_fn=lambda f: 0.0, clock=lambda: 1000.0)
    w.motion_early_min_frames = 2
    w.early_motion_trigger = True
    return w, emitted


def test_remote_motion_equivalence_events_and_candidates():
    seq = [(1, False), (1, True), (0, False), (0, False), (1, True),
           (1, True), (0, False), (0, False), (0, False)]
    wa, ea = _worker(seq)
    wb, eb = _worker(seq)
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    racha = 0
    racha_a = 0
    for i, (m, hay) in enumerate(seq):
        ts = 1000.0 + i * 0.2
        # A: camino local
        wa.process_frame(frame, ts=ts)
        if m == 1:
            racha_a += 1
        elif m is not None:
            racha_a = 0
        # B: metadatos como los publica el hijo de captura
        if m == 1:
            racha += 1
        elif m is not None:
            racha = 0
        meta = {"suppressed": False, "motion": m, "hay": bool(hay),
                "racha": racha, "incipiente": False,
                "bbox": [0.1, 0.1, 0.3, 0.3], "motivo": "normal",
                "brusco": False, "contadores": {}}
        wb.process_frame(frame, ts=ts, motion_info=meta)
        assert wa.event_open == wb.event_open, f"frame {i}"
    assert [c.frame_idx for c in ea] == [c.frame_idx for c in eb]
    assert wa.event_trigger_counts == wb.event_trigger_counts
    assert wa.events == wb.events


def test_remote_suppressed_frame_does_not_feed_motion():
    wa, ea = _worker([(1, True), (1, True)])
    wb, eb = _worker([(1, True), (1, True)])
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    wa.process_frame(frame, ts=1000.0)
    wb.process_frame(frame, ts=1000.0,
                     motion_info={"suppressed": False, "motion": 1,
                                  "hay": True, "racha": 0})
    # Aplica el mismo camino de supresión en ambos (local suppress_until)
    wa._motion_suppress_until = 2000.0
    n_a = wa.process_frame(frame, ts=1000.1)
    n_b = wb.process_frame(frame, ts=1000.1,
                           motion_info={"suppressed": True})
    assert n_a == [] and n_b == []
    assert wa.motion_suppressed_frames == wb.motion_suppressed_frames == 1


def _frames(n=24, h=90, w=120):
    out = []
    for i in range(n):
        img = np.zeros((h, w, 3), dtype=np.uint8)
        x = 10 + i * 3
        img[20:60, x:x + 25] = 255
        out.append(img)
    return out


def test_motion_child_matches_local_detector_and_filters(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "0")
    mcfg = {"segundos_analizar": 2, "porcentaje_mov": 60, "dontCare": 220,
            "fps": 10, "sensibilidad": 1, "threshold": 21, "blur": 21,
            "dilate": 2, "scale": 0.5, "stabilize_s": 0.0,
            "publish_grace_s": 0.0, "keepalive_s": 0.5,
            "rescale_ref": None}
    child = _MotionChild(mcfg, camera_id="16")
    local = MotionDetector(MotionConfig(**{k: v for k, v in mcfg.items()
                                           if k in ("segundos_analizar",
                                                    "porcentaje_mov", "dontCare",
                                                    "fps", "sensibilidad",
                                                    "threshold", "blur",
                                                    "dilate")}))
    import cv2
    published = 0
    for i, fr in enumerate(_frames()):
        ts = 1000.0 + i * 0.1
        red = cv2.resize(fr, None, fx=0.5, fy=0.5)
        m_loc, hay_loc = local.process(red)
        meta, pub = child.process(fr, ts, {})
        assert meta["motion"] == m_loc, f"frame {i}"
        assert bool(meta["hay"]) == bool(hay_loc), f"frame {i}"
        if pub:
            published += 1
    # Con movimiento y keepalive se publica, pero no todos los frames ociosos.
    assert 0 < published <= len(_frames())
    # Sin movimiento: la ventana de 2 s se vacía y solo queda el keepalive
    # (0.5 s), así que la mayoría de fotogramas ociosos NO se publican.
    idle = np.zeros((90, 120, 3), np.uint8)
    pubs = []
    for k in range(50):
        _, pub = child.process(idle, 2000.0 + k * 0.1, {})
        pubs.append(pub)
    tail = pubs[25:]  # tras >2.5 s de calma
    assert any(p is False for p in tail)
    assert sum(1 for p in tail if p) <= 12


def test_motion_child_suppresses_after_decode_errors(monkeypatch):
    monkeypatch.setenv("RF_MOTION_ADAPTIVE", "0")
    mcfg = {"segundos_analizar": 2, "porcentaje_mov": 60, "dontCare": 220,
            "fps": 10, "sensibilidad": 1, "threshold": 21, "blur": 21,
            "dilate": 2, "scale": 0.5, "stabilize_s": 2.0,
            "publish_grace_s": 0.0, "keepalive_s": 0.5}
    child = _MotionChild(mcfg, camera_id="16")
    fr = _frames(1)[0]
    meta, _ = child.process(fr, 1000.0, {"decode_errors": 0, "reconnects": 0})
    assert meta.get("suppressed") is False
    meta, _ = child.process(fr, 1000.1, {"decode_errors": 1, "reconnects": 0})
    assert meta.get("suppressed") is True
    meta, _ = child.process(fr, 1001.0, {"decode_errors": 1, "reconnects": 0})
    assert meta.get("suppressed") is True
    meta, _ = child.process(fr, 1003.0, {"decode_errors": 1, "reconnects": 0})
    assert meta.get("suppressed") is False
