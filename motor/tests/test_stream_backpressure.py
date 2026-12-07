"""Pruebas de sobrecarga sintética del pipeline de stream.

Cubren los criterios de aceptación del cambio 2026-12-07:

- memoria acotada (cola y fotogramas fijados);
- descarte de frames antiguos y política "el más reciente gana";
- recuperación tras saturación;
- ausencia de resultados/públicaciones fuera de orden;
- captura y cruces siguen funcionando con la inferencia saturada.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.evidence_spool import EvidenceSpool
from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker
from motor.stream_inference_worker import InferenceWorker
from motor.stream_service import StreamSupervisor


# ---------------------------------------------------------------- utilidades
class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


class FakeMotion:
    def __init__(self, feed: bool = True):
        self.feed = feed

    def process(self, frame):
        return (1 if self.feed else 0, self.feed)

    def hay_ahora(self):
        return self.feed


class FakeTracker:
    """Tracker de cruces que reporta un cruce por fotograma."""

    def __init__(self, every: int = 5):
        self.every = every
        self.calls = 0

    def process(self, frame, ts, original_size=None):
        self.calls += 1
        return [object()] if self.calls % self.every == 0 else []


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


class FakeStore:
    def __init__(self, persons=None):
        self._p = dict(persons or {"P1": [_unit([1, 0, 0, 0])]})

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, *a, **kw):
        return None


class FakeSink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"


class ListBroker:
    """Broker fake que entrega candidatos en el orden dado."""

    def __init__(self, items):
        self.items = list(items)
        self.completed = []

    def pop_with_meta(self):
        if not self.items:
            return None, 0.0
        return self.items.pop(0), 0.0

    def pop(self):
        return self.pop_with_meta()[0]

    def complete(self, c):
        self.completed.append(c.candidate_id)

    def pending(self):
        return len(self.items)


class FakeSupervisor:
    def __init__(self):
        self.completed = []

    def complete_with(self, release, candidate):
        self.completed.append(candidate.candidate_id)
        release(candidate)


class FakeFace:
    def __init__(self, embedding):
        self.embedding = embedding
        self.bbox = (0, 0, 400, 400)
        self.det_score = 0.95


def _cfg(**kw):
    from motor.core.config import Config

    cfg = Config()
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 2
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _inference_worker(tmp_path, items, *, sink=None, max_frame_age_s=30.0):
    from motor.core.identity_service import AutonomousIdentityService

    broker = ListBroker(items)
    sup = FakeSupervisor()
    cfg = _cfg()
    store = FakeStore()
    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: None,
        store=store, cfg=cfg, sink=sink,
        identity=AutonomousIdentityService(store, cfg), generation="g1",
        local_id=1, review_root=str(tmp_path),
        analyze_fn=lambda img: [FakeFace(_unit([1, 0, 0, 0]))],
        decode_fn=lambda j: "img",
        crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes",
        max_frame_age_s=max_frame_age_s,
    )
    return w, broker


def _cand(cid: str, idx: int, ts: float, cam: str = "17") -> FrameCandidate:
    return FrameCandidate(candidate_id=cid, event_id="evt", local_id=1,
                          camera_id=cam, frame_idx=idx, frame_ts=ts, bucket_idx=0)


# ------------------------------------------------- 1. broker bajo sobrecarga
def test_broker_bounded_under_overload_and_recovers():
    t = Clock()
    b = CandidateBroker(max_items=8, max_per_camera=2, max_frame_age_s=5.0,
                        clock=t)
    pending_peak = 0
    for i in range(600):
        t.advance(0.1)
        b.submit(_cand(f"c{i}", i, ts=t()))
        pending_peak = max(pending_peak, b.pending())
        # Consumidor 20x más lento que el productor.
        if i % 20 == 0:
            c = b.pop()
            if c is not None:
                b.complete(c)
    assert pending_peak <= 8
    assert b.pending() <= 8
    # Al ponerse al día, la cola converge a cero sin reiniciar nada.
    while True:
        c = b.pop()
        if c is None:
            break
        b.complete(c)
    assert b.pending() == 0 and b.in_flight() == 0


def test_broker_discards_old_frames_preferring_latest():
    t = Clock()
    b = CandidateBroker(max_items=4, max_per_camera=2, max_frame_age_s=3.0,
                        clock=t)
    b.submit(_cand("viejo", 1, ts=t()))
    t.advance(10.0)                     # el pendiente caduca
    assert b.submit(_cand("nuevo", 2, ts=t())) == SubmitResult.ACCEPTED
    got = b.pop()
    assert got.candidate_id == "nuevo"
    assert b.stats()["dropped_stale"] >= 1


# ------------------------------------- 2. captura y cruces bajo saturación
def test_capture_and_crossings_survive_inference_overload(tmp_path):
    t = Clock()
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    broker = CandidateBroker(max_items=6, max_per_camera=2, max_frame_age_s=4.0,
                             clock=t)
    spool = EvidenceSpool(tmp_path)
    holder = {}
    sup = StreamSupervisor(
        spool=spool, broker=broker, generation="g1",
        release=lambda c: holder["w"].release_candidate(c))
    broker.on_evict = sup.drop_evicted

    tracker = FakeTracker(every=5)
    crossings = []

    worker = CameraWorker(
        local_id=1, camera_id="17", buffer=buf,
        selector=CandidateSelector(SelectorConfig(bucket_ms=100, min_gap_ms=100)),
        on_candidate=lambda c: sup.submit(holder["w"], c),
        on_event_closed=lambda e: None,
        motion_detector=FakeMotion(True),
        encoder=lambda f: b"j" * 200,
        resize=lambda f: f,
        quality_fn=lambda f: 0.0,
        clock=t, event_end_grace_s=1.0, crossing_tracker=tracker,
        on_crossing=lambda evs, frame, ts: crossings.extend(evs),
    )
    holder["w"] = worker

    # 60 s de movimiento continuo con la inferencia PARADA (sin consumidor).
    for _ in range(600):
        t.advance(0.1)
        worker.process_frame("frame")

    assert worker.frames == 600
    assert tracker.calls == 600                 # los cruces se siguen evaluando
    assert len(crossings) == 120                # 600/5
    assert worker.crossings == 120
    # Memoria acotada: cola y fotogramas fijados no crecen con el tiempo.
    assert broker.pending() <= 6
    assert buf.stats()["pinned"] <= 6

    # Al arrancar el consumidor, todo se drena y ningún frame queda fijado.
    while True:
        c = broker.pop()
        if c is None:
            break
        sup.complete_candidate(holder["w"], c)
    assert broker.pending() == 0
    assert buf.stats()["pinned"] == 0


# --------------------------------------- 3. frescura y orden en el worker
def test_stale_frame_is_skipped_without_inference(tmp_path):
    sink = FakeSink()
    now = time.time()
    w, broker = _inference_worker(
        tmp_path, [_cand("viejo", 10, now - 120.0)], sink=sink)
    assert w.process_once() == 0
    assert w.stale_skipped == 1
    assert sink.calls == []
    assert broker.pending() == 0        # se sacó y se completó, no se infirió


def test_out_of_order_frame_never_publishes(tmp_path):
    sink = FakeSink()
    now = time.time()
    w, broker = _inference_worker(
        tmp_path, [_cand("nuevo", 10, now), _cand("viejo", 3, now + 0.1)],
        sink=sink)
    assert w.process_once() == 1
    assert len(sink.calls) == 1
    assert w.process_once() == 0
    assert w.out_of_order == 1
    assert len(sink.calls) == 1          # el resultado atrasado no se publica
    assert broker.pending() == 0         # pero tampoco se queda colgado


def test_older_timestamp_cannot_override_a_newer_publication(tmp_path):
    sink = FakeSink()
    now = time.time()
    w, _broker = _inference_worker(
        tmp_path, [_cand("primero", 1, now), _cand("atrasado", 2, now - 10.0)],
        sink=sink)
    w.process_once()
    w.process_once()
    assert len(sink.calls) == 1
    assert w.publish_skipped_stale == 1


def test_worker_recovers_after_saturation(tmp_path):
    sink = FakeSink()
    now = time.time()
    items = [_cand(f"c{i}", i, now) for i in range(50)]
    w, broker = _inference_worker(tmp_path, items, sink=sink)
    for _ in range(50):
        w.process_once()
    assert broker.pending() == 0
    assert w.processed == 50
    assert w.errors == 0
    assert len(sink.calls) == 50       # la misma identidad, siempre fresca


def test_status_metrics_survive_concurrent_mutation(tmp_path):
    """`processed_fps` y `stats()` no pueden romper con deque mutado.

    El hilo de captura añade muestras a `_proc_samples` y los hilos de
    inferencia a las series de latencia mientras el hilo de estado las resume:
    iterar el deque en vivo lanzaba `RuntimeError: deque mutated during
    iteration` y el runner dejaba de escribir el estado (y de evaluar salud).
    """
    import threading

    # Camera worker: productor de muestras en paralelo al resumen.
    buf = StreamRingBuffer()
    worker = CameraWorker(
        local_id=1, camera_id="17", buffer=buf,
        selector=CandidateSelector(SelectorConfig(bucket_ms=100)),
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=FakeMotion(False),
        encoder=lambda f: b"j", resize=lambda f: f,
        quality_fn=lambda f: 0.0,
    )
    stop = threading.Event()

    def producer():
        import time as _t
        while not stop.is_set():
            worker._proc_samples.append((_t.monotonic(), worker.frames))
            worker.frames += 1
            # Ventana acotada, como en producción (el deque se recorta solo).
            while len(worker._proc_samples) > 50:
                worker._proc_samples.popleft()

    th = threading.Thread(target=producer, daemon=True)
    th.start()
    try:
        for _ in range(2000):
            worker.processed_fps(60.0)   # nunca debe lanzar
    finally:
        stop.set()
        th.join(timeout=2)

    # Worker de inferencia: series de latencia mutadas mientras se resumen.
    now = time.time()
    w, _broker = _inference_worker(tmp_path, [_cand(f"c{i}", i, now) for i in range(5)])
    stop2 = threading.Event()

    def producer2():
        while not stop2.is_set():
            w._latency.append(1.0)
            w._frame_age.append(2.0)
            w._queue_wait.append(0.5)
            w._end_to_end.append(3.0)

    th2 = threading.Thread(target=producer2, daemon=True)
    th2.start()
    try:
        for _ in range(2000):
            assert w.stats()["latency_s"]["n"] >= 0
    finally:
        stop2.set()
        th2.join(timeout=2)


def test_latency_metrics_are_reported(tmp_path):
    now = time.time()
    w, _broker = _inference_worker(tmp_path, [_cand("c0", 0, now)])
    w.process_once()
    st = w.stats()
    for key in ("latency_s", "queue_wait_s", "frame_age_s", "end_to_end_s"):
        assert key in st
        assert st[key]["n"] >= 1
        assert st[key]["p95"] >= st[key]["p50"]
    assert w.health()["heartbeat_age_s"] >= 0.0
