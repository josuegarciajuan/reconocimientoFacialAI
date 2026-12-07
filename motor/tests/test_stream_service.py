"""Tests del supervisor (broker + spool + cierre de evento)."""
from __future__ import annotations

from motor.core.evidence_spool import EvidenceSpool
from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_service import StreamSupervisor


class FakeWorker:
    def __init__(self, buffer: StreamRingBuffer):
        self.buffer = buffer
        self.released: list[str] = []

    def release_candidate(self, candidate: FrameCandidate) -> None:
        self.released.append(candidate.candidate_id)
        self.buffer.unpin(candidate.frame_idx)


def _cand(cid: str, frame_idx: int = 0, priority: int = 1) -> FrameCandidate:
    return FrameCandidate(
        candidate_id=cid, event_id="evt", local_id=1, camera_id="17",
        frame_idx=frame_idx, frame_ts=1000.0 + frame_idx, bucket_idx=0,
        priority=priority,
    )


def _setup(tmp_path, max_items=10, persist_on_close=False):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    for i in range(5):
        buf.push(i, 1000.0 + i, b"j" * 50)
    worker = FakeWorker(buf)
    spool = EvidenceSpool(tmp_path)
    # Reloj fijo: los fixtures usan frame_ts=1000.0 y deben considerarse frescos.
    broker = CandidateBroker(max_items=max_items, max_per_camera=10,
                             clock=lambda: 1000.0)
    sup = StreamSupervisor(spool=spool, broker=broker, generation="g1",
                           persist_on_close=persist_on_close,
                           release=worker.release_candidate)
    return buf, worker, spool, broker, sup


def test_submit_accepted_keeps_frame_pinned(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    c = _cand("a")
    buf.pin(c.frame_idx)
    assert sup.submit(worker, c) == SubmitResult.ACCEPTED
    assert worker.released == []
    assert sup.stats()["queued"] == 1


def test_submit_duplicate_releases_frame(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    c = _cand("a")
    buf.pin(c.frame_idx)
    sup.submit(worker, c)
    assert sup.submit(worker, c) == SubmitResult.DUPLICATE
    assert worker.released == ["a"]


def test_submit_full_persists_packet_and_releases(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path, max_items=1)
    first = _cand("a", 0)
    # Menos urgente que lo pendiente: no puede desbancarlo (FULL).
    second = _cand("b", 1, priority=3)
    buf.pin(0)
    buf.pin(1)
    sup.submit(worker, first)                 # llena la cola
    assert sup.submit(worker, second) == SubmitResult.FULL
    assert "b" in worker.released
    assert spool.stats().pending == 1


def test_submit_stale_releases_without_spool(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    broker.max_frame_age_s = 1.0
    broker.clock = lambda: 10_000.0            # el fixture (ts=1000) está viejo
    c = _cand("viejo", 0)
    buf.pin(0)
    assert sup.submit(worker, c) == SubmitResult.STALE
    assert "viejo" in worker.released
    assert spool.stats().pending == 0


def test_broker_eviction_releases_frame(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path, max_items=10)
    broker.max_per_camera = 1
    broker.on_evict = sup.drop_evicted
    buf.pin(0)
    buf.pin(1)
    c1, c2 = _cand("a", 0), _cand("b", 1)
    assert sup.submit(worker, c1) == SubmitResult.ACCEPTED
    assert sup.submit(worker, c2) == SubmitResult.ACCEPTED
    assert "a" in worker.released            # reemplazado: frame liberado
    assert sup.evicted_replaced == 1
    assert sup.stats()["queued"] == 1


def test_event_close_without_evidence_releases_all(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    cands = [_cand("a", 0), _cand("b", 1)]
    buf.pin(0)
    buf.pin(1)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": False,
                                 "reasons": (), "candidates": cands})
    assert sorted(worker.released) == ["a", "b"]
    assert spool.stats().pending == 0


def test_event_close_with_evidence_persists_packet(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path, persist_on_close=True)
    cands = [_cand("a", 0), _cand("b", 1)]
    buf.pin(0)
    buf.pin(1)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": True,
                                 "reasons": ("face",), "candidates": cands})
    assert spool.stats().pending == 1
    assert sorted(worker.released) == ["a", "b"]


def test_drop_candidate_releases_without_spool(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    c = _cand("d", 0)
    buf.pin(0)
    sup.drop_candidate(worker, c)
    assert worker.released == ["d"]
    assert spool.stats().pending == 0
    assert broker.pending() == 0


def test_event_close_does_not_persist_by_default(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    sup.clip_writer = FakeClipWriter()
    c = _cand("a", 0)
    buf.pin(0)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": True,
                                 "reasons": ("face",), "candidates": [c]})
    assert spool.stats().pending == 0
    assert len(sup.clip_writer.jobs) == 1


def test_event_close_keeps_frames_still_queued(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    c = _cand("a", 0)
    buf.pin(0)
    sup.submit(worker, c)                     # en vuelo (queued)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": False,
                                 "reasons": (), "candidates": [c]})
    assert worker.released == []
    assert buf.get(0).pinned


def test_complete_candidate_releases_and_dedupes(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    c = _cand("a", 0)
    buf.pin(0)
    sup.submit(worker, c)
    sup.complete_candidate(worker, c)
    assert worker.released == ["a"]
    assert broker.in_flight() == 0
    assert sup.stats()["queued"] == 0


class FakeClipWriter:
    def __init__(self, ok=True):
        self.jobs = []
        self.ok = ok

    def submit(self, job):
        self.jobs.append(job)
        return self.ok

    def stats(self):
        return {"submitted": len(self.jobs)}


def test_event_with_evidence_submits_clip(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    sup.clip_writer = FakeClipWriter()
    c = _cand("a", 0)
    buf.pin(0)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": True,
                                 "reasons": ("face",), "candidates": [c]})
    assert len(sup.clip_writer.jobs) == 1
    assert sup.clip_writer.jobs[0].event_id == "evt"
    assert sup.clips_submitted == 1


def test_clip_fps_follows_real_frame_timestamps(tmp_path):
    """El clip usa el ritmo REAL de los fotogramas del búfer (no 12 fps fijos)."""
    buf, worker, spool, broker, sup = _setup(tmp_path)
    sup.clip_writer = FakeClipWriter()
    cands = [_cand("a", 0), _cand("b", 1), _cand("c", 2)]
    for i in range(3):
        buf.pin(i)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": True,
                                 "reasons": ("face",), "candidates": cands})
    job = sup.clip_writer.jobs[0]
    # Búfer: 5 fotogramas de 1000.0 a 1004.0 -> 4 intervalos en 4 s = 1 fps.
    assert job.fps == 1


def test_event_without_evidence_submits_no_clip(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    sup.clip_writer = FakeClipWriter()
    c = _cand("a", 0)
    buf.pin(0)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": False,
                                 "reasons": (), "candidates": [c]})
    assert sup.clip_writer.jobs == []


def test_clip_queue_full_is_counted(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path)
    sup.clip_writer = FakeClipWriter(ok=False)
    c = _cand("a", 0)
    buf.pin(0)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": True,
                                 "reasons": ("face",), "candidates": [c]})
    assert sup.clips_dropped == 1


def test_persist_is_idempotent_per_candidate(tmp_path):
    buf, worker, spool, broker, sup = _setup(tmp_path, persist_on_close=True)
    c = _cand("a", 0)
    buf.pin(0)
    ev = {"event_id": "evt", "keep_evidence": True, "reasons": ("face",), "candidates": [c]}
    sup.on_event_closed(worker, ev)
    sup.on_event_closed(worker, ev)
    assert spool.stats().pending == 1
