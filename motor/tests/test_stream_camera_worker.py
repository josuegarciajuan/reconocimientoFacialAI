"""Tests del worker de cámara (sin RTSP ni modelos)."""
from __future__ import annotations

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker


class FakeMotion:
    def __init__(self):
        self.feed = False

    def process(self, frame):
        return (1 if self.feed else 0, self.feed)

    def hay_ahora(self):
        return self.feed


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += d


def _worker(clock: Clock):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = FakeMotion()
    emitted, closed = [], []
    w = CameraWorker(
        local_id=1, camera_id="17", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=closed.append,
        motion_detector=motion,
        encoder=lambda f: b"j" * 100,
        resize=lambda f: f,
        quality_fn=lambda f: 0.0,
        clock=clock, event_end_grace_s=1.5,
    )
    return w, buf, motion, emitted, closed


def test_no_motion_no_event():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    for _ in range(5):
        clock.advance(0.1)
        assert w.process_frame("frame") == []
    assert emitted == [] and closed == []
    assert w.events == 0


def test_motion_opens_event_and_emits_candidate():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    motion.feed = True
    out = w.process_frame("frame")
    assert len(out) == 1
    assert w.event_open and w.event_id is not None
    assert buf.get(0) is not None and buf.get(0).pinned


def test_event_closes_after_grace_without_motion():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    motion.feed = True
    w.process_frame("f")
    motion.feed = False
    clock.advance(1.0)
    w.process_frame("f")          # aún dentro de la gracia
    assert closed == []
    clock.advance(1.0)
    w.process_frame("f")          # supera 1,5 s sin movimiento
    assert len(closed) == 1
    assert closed[0]["keep_evidence"] is False
    assert w.event_open is False


def test_mark_face_found_keeps_evidence_and_reason():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    w.mark_face_found()
    motion.feed = True
    w.process_frame("f")
    assert emitted and emitted[0].keep_evidence is True
    assert "face" in emitted[0].reasons


def test_mark_crossing_and_alarm():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    w.mark_crossing()
    w.mark_alarm()
    motion.feed = True
    w.process_frame("f")
    assert set(emitted[0].reasons) >= {"crossing", "alarm"}


def test_release_candidate_unpins():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    motion.feed = True
    c = w.process_frame("f")[0]
    assert buf.get(c.frame_idx).pinned
    w.release_candidate(c)
    assert not buf.get(c.frame_idx).pinned


def test_multiple_buckets_emit_multiple_candidates():
    clock = Clock()
    w, buf, motion, emitted, closed = _worker(clock)
    motion.feed = True
    for _ in range(3):
        clock.advance(0.5)
        w.process_frame("f")
    assert len(emitted) >= 3
    buckets = {c.bucket_idx for c in emitted}
    assert len(buckets) == 3


def test_long_event_is_closed_and_reopened():
    clock = Clock()
    buf = StreamRingBuffer(max_seconds=600, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = FakeMotion()
    emitted, closed = [], []
    w = CameraWorker(
        local_id=1, camera_id="17", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=closed.append,
        motion_detector=motion,
        encoder=lambda f: b"j" * 100,
        clock=clock, resize=lambda f: f, quality_fn=lambda f: 0.0,
        max_event_s=10.0,
    )
    motion.feed = True
    w.process_frame("f")          # abre evento
    clock.advance(11)
    w.process_frame("f")          # cierra el anterior y abre uno nuevo
    assert len(closed) == 1
    assert w.event_open is True
    assert closed[0]["event_id"] != w.event_id


def test_run_requires_url():
    clock = Clock()
    w, *_ = _worker(clock)
    try:
        w.run(max_frames=1)
    except RuntimeError as exc:
        assert "RTSP" in str(exc)
    else:
        raise AssertionError("se esperaba RuntimeError sin url")
