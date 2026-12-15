"""Tests del worker de cámara (sin RTSP ni modelos)."""
from __future__ import annotations

import time

import numpy as np

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker


class FakeCapture:
    """Captura falsa: consume resultados y luego entrega frames buenos."""

    def __init__(self, results=None):
        # Referencia compartida a propósito: varias capturas seguidas pueden
        # consumir la misma secuencia de fallos (simula reconexiones).
        self.results = results if results is not None else []
        self.released = False

    def isOpened(self):  # noqa: N802 — imita la API de cv2
        return True

    def read(self):
        if self.results:
            return self.results.pop(0)
        return (True, "frame")

    def release(self):
        self.released = True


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


def _worker(clock: Clock, **kwargs):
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
        **kwargs,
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


def test_crossing_opens_event_and_marks_evidence():
    clock = Clock()
    recibidos = []

    class FakeTracker:
        def __init__(self):
            self.calls = 0

        def process(self, frame, ts, original_size=None):
            self.calls += 1
            return ["cruce"] if self.calls == 1 else []

    tracker = FakeTracker()
    w, buf, motion, emitted, closed = _worker(
        clock, crossing_tracker=tracker,
        on_crossing=lambda evs, frame, ts: recibidos.append((evs, frame, ts)),
    )
    frame = np.zeros((20, 20, 3), dtype=np.uint8)
    out = w.process_frame(frame)          # sin movimiento: solo el cruce
    assert w.crossings == 1
    assert w.event_open is True           # el cruce abre evento por sí solo
    assert len(out) == 1
    assert out[0].keep_evidence is True
    assert "crossing" in out[0].reasons
    assert recibidos and recibidos[0][0] == ["cruce"]
    assert recibidos[0][1] is frame


def test_crossing_failure_never_breaks_capture():
    clock = Clock()
    motion_feed = []

    class BrokenTracker:
        def process(self, frame, ts, original_size=None):
            raise RuntimeError("fallo simulado")

    w, buf, motion, emitted, closed = _worker(
        clock, crossing_tracker=BrokenTracker())
    motion.feed = True
    motion_feed.append(w.process_frame(np.zeros((20, 20, 3), dtype=np.uint8)))
    assert "fallo simulado" in w.last_crossing_error
    assert emitted, "la captura debe seguir emitiendo candidatos"
    assert w.event_open is True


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


def test_run_reconnects_forever_until_frames():
    """Tras N lecturas fallidas reconecta y sigue; no se rinde."""
    clock = Clock()
    w, *_ = _worker(clock, url="rtsp://u:p@cam/stream",
                    reconnect_backoff_s=0.001, reconnect_backoff_max_s=0.002,
                    reconnect_attempts=1)  # obsoleto: no debe limitar

    resultados = [(False, None), (False, None), (False, None)]

    def opener(url, open_ms, read_ms):
        return FakeCapture(resultados)

    processed = w.run(max_frames=3, open_capture=opener)
    assert processed == 3
    assert w.frames == 3
    assert w.reconnects >= 3
    assert w.last_frame_ts > 0
    assert w.last_error == "límite de fotogramas alcanzado"


def test_run_passes_timeouts_to_opener():
    clock = Clock()
    w, *_ = _worker(clock, url="rtsp://cam/stream",
                    open_timeout_ms=1234, read_timeout_ms=5678,
                    reconnect_backoff_s=0.001)
    seen = {}

    def opener(url, open_ms, read_ms):
        seen.update(url=url, open_ms=open_ms, read_ms=read_ms)
        return FakeCapture()

    assert w.run(max_frames=1, open_capture=opener) == 1
    assert seen == {"url": "rtsp://cam/stream", "open_ms": 1234, "read_ms": 5678}
    assert w.open_timeout_ms == 1234 and w.read_timeout_ms == 5678


def test_stop_during_backoff_cuts_fast():
    clock = Clock()
    w, *_ = _worker(clock, url="rtsp://cam/stream",
                    reconnect_backoff_s=30.0, reconnect_backoff_max_s=30.0)
    checks = {"n": 0}

    def stop():
        checks["n"] += 1
        return checks["n"] > 4

    def opener(url, open_ms, read_ms):
        return FakeCapture([(False, None)] * 50)

    t0 = time.monotonic()
    processed = w.run(stop=stop, open_capture=opener)
    elapsed = time.monotonic() - t0
    assert processed == 0
    assert elapsed < 5.0          # no espera los 30 s de backoff
    assert w.last_error            # conserva el motivo de la última lectura


def test_open_error_never_leaks_credentials():
    clock = Clock()
    w, *_ = _worker(clock, url="rtsp://user:secret@cam/stream",
                    reconnect_backoff_s=0.001)

    def opener(url, open_ms, read_ms):
        raise RuntimeError(f"fallo abriendo {url}")

    processed = w.run(max_frames=1, stop=lambda: w.reconnects >= 1,
                      open_capture=opener)
    assert processed == 0
    assert "secret" not in w.last_error
    assert "rtsp://" not in w.last_error


def test_processed_fps_por_ventana():
    clock = Clock()
    w, *_ = _worker(clock, fps=1000)
    assert w.processed_fps(60.0) is None
    for _ in range(10):
        w.process_frame("f")
        time.sleep(0.01)
    fps = w.processed_fps(60.0)
    assert fps is not None and fps > 0


def test_early_motion_opens_event_without_waiting_threshold():
    """Un solo fotograma con movimiento abre evento y emite candidato.

    Antes el disparador esperaba a que la ventana acumulara `porcentaje_mov`
    (en el hotel: 36 frames ≈ 4,5 s) y los pases cortos no llegaban al detector.
    """
    clock = Clock()
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))

    class PulseMotion:
        def process(self, frame):
            return 1, False        # movimiento sí, porcentaje de ventana no

        def hay_ahora(self):
            return False

    w = CameraWorker(
        local_id=3, camera_id="40", buffer=buf, selector=sel,
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=PulseMotion(), encoder=lambda f: b"j" * 10,
        resize=lambda f: f, clock=clock, early_motion_trigger=True)
    out = w.process_frame("frame")
    assert w.event_open and len(out) == 1

    w2 = CameraWorker(
        local_id=3, camera_id="40", buffer=buf, selector=sel,
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=PulseMotion(), encoder=lambda f: b"j" * 10,
        resize=lambda f: f, clock=clock, early_motion_trigger=False)
    assert w2.process_frame("frame") == [] and not w2.event_open
