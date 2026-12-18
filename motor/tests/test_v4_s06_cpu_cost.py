"""Regresión V4/S06 — coste dominante: gris, calidad diferida y caché de spool.

Verifica que las optimizaciones eliminan trabajo redundante SIN cambiar las
decisiones observables: movimiento equivalente, candidatos idénticos al medir o
no la calidad, cruces sin retención de originales cuando no hay líneas y stats
del spool correctos con caché de tamaños por paquete.
"""
from __future__ import annotations

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.evidence_spool import EvidenceSpool
from motor.core.motion import MotionConfig, MotionDetector
from motor.core.pipeline_contracts import (EvidencePacket, FrameCandidate,
                                           InstanceRef)
from motor.core.stream_buffer import StreamRingBuffer
from motor.core.stream_crossings import CameraCrossingTracker
from motor.stream_camera_worker import CameraWorker


class _OldMotion:
    """Implementación previa (blur/absdiff en BGR + cvtColor posterior)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.prevFrame = None
        self.last_bbox_norm = None

    def process(self, frame):
        cfg = self.cfg
        output = cv2.GaussianBlur(frame, (cfg.blur, cfg.blur), 0)
        if self.prevFrame is None:
            self.prevFrame = output
            return None, False
        delta = cv2.absdiff(self.prevFrame, output)
        delta = cv2.cvtColor(delta, cv2.COLOR_BGR2GRAY)
        thresh = cv2.threshold(delta, cfg.threshold, 255,
                               cv2.THRESH_BINARY)[1]
        thresh = cv2.dilate(thresh, None, iterations=cfg.dilate)
        cnts, _ = cv2.findContours(thresh.copy(), cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        motion = 1 if cnts and max(cv2.contourArea(c)
                                   for c in cnts) >= cfg.dontCare else 0
        self.prevFrame = output
        return motion, False


def test_motion_gris_equivalente_a_bgr():
    rng = np.random.default_rng(7)
    h, w = 180, 320
    cfg = MotionConfig(fps=8, blur=21, threshold=21, dilate=2)
    new = MotionDetector(cfg)
    old = _OldMotion(cfg)
    base = (rng.random((h, w, 3)) * 255).astype(np.uint8)
    frames = []
    for i in range(40):
        f = base.copy()
        f[30:90, 20 + i * 4:70 + i * 4] = 230
        noise = rng.integers(-5, 6, (h, w, 3), dtype=np.int16)
        frames.append(np.clip(f.astype(np.int16) + noise, 0, 255).astype(np.uint8))
    for _ in range(10):  # frames casi estáticos (solo ruido)
        noise = rng.integers(-4, 5, (h, w, 3), dtype=np.int16)
        frames.append(np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8))
    res_new = [new.process(f)[0] for f in frames]
    res_old = [old.process(f)[0] for f in frames]
    assert res_new == res_old


def test_would_need_quality_es_sound():
    cfg = SelectorConfig(bucket_ms=500, max_alt_per_bucket=2, min_gap_ms=8000,
                         burst_ms=(0, 500, 1200, 2500))
    # Recorre tiempos y calidades: si would_need_quality es False, offer con
    # cualquier calidad debe devolver None.
    for start in (0.0, 0.25):
        for dt in (0.0, 0.1, 0.5, 1.2, 2.5, 3.0, 8.0, 8.5, 16.0):
            for q in (0.0, 0.2, 0.5, 1.0):
                sel = CandidateSelector(cfg)
                sel.begin_event("ev", 1, "14", 1000.0)
                # consume el primer candidato
                sel.offer(0, 1000.0 + start, quality=0.1)
                ts = 1000.0 + start + dt
                need = sel.would_need_quality(ts)
                got = sel.offer(1, ts, quality=q)
                if not need:
                    assert got is None, (start, dt, q)


class _EagerSelector(CandidateSelector):
    """Selector que siempre pide calidad (comportamiento previo)."""

    def would_need_quality(self, frame_ts):  # noqa: D401
        return True


class _FakeMotion:
    def process(self, frame):
        return (1, True)


def _run_worker(selector_cls):
    clock = [1000.0]
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = selector_cls(SelectorConfig(bucket_ms=500, max_alt_per_bucket=2,
                                      min_gap_ms=8000,
                                      burst_ms=(0, 500, 1200, 2500)))
    emitted, closed = [], []
    w = CameraWorker(
        local_id=1, camera_id="14", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=closed.append,
        motion_detector=_FakeMotion(),
        encoder=lambda f: b"j" * 50,
        resize=lambda f: f,
        quality_fn=lambda f: 0.37,
        clock=lambda: clock[0],
        event_end_grace_s=1.5,
        fps=8,
    )
    for i in range(80):
        clock[0] += 0.125
        w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8))
    return emitted, closed


def test_calidad_diferida_emite_los_mismos_candidatos():
    lazy, _ = _run_worker(CandidateSelector)
    eager, _ = _run_worker(_EagerSelector)
    assert [c.candidate_id for c in lazy] == [c.candidate_id for c in eager]
    assert [c.frame_idx for c in lazy] == [c.frame_idx for c in eager]
    assert [c.quality for c in lazy] == [c.quality for c in eager]


def test_camera_worker_no_mide_calidad_si_selector_la_descarta():
    calls = []

    class _NoEmit(CandidateSelector):
        def would_need_quality(self, frame_ts):
            return False

        def offer(self, *a, **kw):
            return None

    clock = [1000.0]
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    w = CameraWorker(
        local_id=1, camera_id="14", buffer=buf,
        selector=_NoEmit(SelectorConfig()), on_candidate=lambda c: None,
        on_event_closed=lambda e: None, motion_detector=_FakeMotion(),
        encoder=lambda f: b"j" * 10, resize=lambda f: f,
        quality_fn=lambda f: calls.append(1) or 0.0,
        clock=lambda: clock[0], fps=8,
    )
    for _ in range(5):
        clock[0] += 0.125
        w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8))
    assert calls == []


def test_crossings_sin_lineas_no_retiene_originales():
    tracker = CameraCrossingTracker("14", [], None)
    for _ in range(5):
        tracker.process(np.zeros((16, 16, 3), dtype=np.uint8), 1.0)
    assert len(tracker._recent_originals) == 0


def _packet(i: int) -> EvidencePacket:
    c = FrameCandidate(
        candidate_id=f"c{i}", event_id=f"e{i}", local_id=1, camera_id="14",
        frame_idx=i, frame_ts=1.0, bucket_idx=0)
    return EvidencePacket(
        packet_id=f"p{i}", event_id=f"e{i}",
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=1, camera_id="14", generation="g1", started_at=1.0,
        ended_at=1.0, candidates=[c], files={}, config_hash="h",
        reasons=("face",), created_at=1.0)


def test_spool_stats_correcto_y_cachea_tamanos(tmp_path):
    spool = EvidenceSpool(tmp_path)
    for i in range(3):
        pkt = _packet(i)
        spool.write_packet(pkt, {f"c{i}": b"x" * (100 + i)})
    stats = spool.stats()
    assert stats.pending == 3
    assert stats.bytes_total > 300  # 3 jpegs (100+101+102) + 3 manifests
    disk = sum(f.stat().st_size for f in tmp_path.rglob("*") if f.is_file())
    assert stats.bytes_total == disk
    # Segunda llamada: no debe volver a recorrer ficheros de paquetes ya vistos.
    original = spool._packet_size_mtime
    calls = []

    def _counting(path):
        calls.append(path)
        return original(path)

    spool._packet_size_mtime = _counting
    stats2 = spool.stats()
    assert stats2.pending == 3 and stats2.bytes_total == stats.bytes_total
    assert calls == []
