"""Tests del broker de inferencia (prioridad, dedupe y backpressure)."""
from __future__ import annotations

from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import CandidatePriority, FrameCandidate


def _cand(cid: str, priority: int = int(CandidatePriority.NEW_EVENT)) -> FrameCandidate:
    return FrameCandidate(
        candidate_id=cid,
        event_id="evt",
        local_id=1,
        camera_id="17",
        frame_idx=0,
        frame_ts=1000.0,
        bucket_idx=0,
        priority=priority,
    )


def test_accept_then_duplicate():
    b = CandidateBroker()
    assert b.submit(_cand("a")) == SubmitResult.ACCEPTED
    assert b.submit(_cand("a")) == SubmitResult.DUPLICATE
    assert b.stats()["accepted"] == 1
    assert b.stats()["duplicates"] == 1


def test_priority_order_alarm_first():
    b = CandidateBroker()
    b.submit(_cand("bg", int(CandidatePriority.BACKGROUND)))
    b.submit(_cand("new", int(CandidatePriority.NEW_EVENT)))
    b.submit(_cand("alarm", int(CandidatePriority.ALARM)))
    order = [b.pop().candidate_id for _ in range(3)]
    assert order == ["alarm", "new", "bg"]


def test_full_invokes_overflow_handler():
    seen = []
    b = CandidateBroker(max_items=1, overflow_handler=seen.append)
    assert b.submit(_cand("a")) == SubmitResult.ACCEPTED
    assert b.submit(_cand("b")) == SubmitResult.FULL
    assert [c.candidate_id for c in seen] == ["b"]
    assert b.stats()["overflows"] == 1


def test_pop_marks_in_flight_and_skips_same():
    b = CandidateBroker()
    b.submit(_cand("a"))
    first = b.pop()
    assert first is not None and first.candidate_id == "a"
    assert b.in_flight() == 1
    assert b.pop() is None


def test_complete_frees_in_flight():
    b = CandidateBroker()
    b.submit(_cand("a"))
    c = b.pop()
    b.complete(c)
    assert b.in_flight() == 0
    assert b.stats()["completed"] == 1


def test_requeue_puts_back_in_flight_candidate():
    b = CandidateBroker()
    b.submit(_cand("a"))
    c = b.pop()
    b.requeue(c, priority=int(CandidatePriority.ALARM))
    assert b.in_flight() == 0
    again = b.pop()
    assert again is not None and again.candidate_id == "a"


def test_completed_candidate_stays_deduped():
    b = CandidateBroker()
    c = _cand("a")
    b.submit(c)
    b.complete(b.pop())
    assert b.submit(c) == SubmitResult.DUPLICATE


def test_oldest_pending_age():
    import time as _t
    b = CandidateBroker()
    assert b.oldest_pending_age_s() == 0.0
    b.submit(_cand("a"))
    _t.sleep(0.02)
    assert b.oldest_pending_age_s() >= 0.01
    assert b.stats()["oldest_pending_s"] >= 0.01


def test_concurrent_submit_is_consistent():
    import threading
    b = CandidateBroker(max_items=1000)
    def worker(n):
        for i in range(50):
            b.submit(_cand(f"t{n}-{i}"))
    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert b.stats()["accepted"] == 200
    assert b.pending() == 200


def test_stats_and_clear():
    b = CandidateBroker()
    b.submit(_cand("a"))
    b.submit(_cand("b"))
    st = b.stats()
    assert st["pending"] == 2 and st["saturated"] is False
    b.clear()
    assert b.pending() == 0 and b.in_flight() == 0
