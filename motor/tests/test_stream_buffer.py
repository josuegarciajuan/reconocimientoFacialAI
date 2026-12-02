"""Tests del búfer circular de fotogramas en RAM."""
from __future__ import annotations

from motor.core.stream_buffer import StreamRingBuffer


def _jpeg(n: int) -> bytes:
    return b"x" * n


def test_push_and_get():
    buf = StreamRingBuffer(max_seconds=10, max_bytes=10_000)
    buf.push(1, 100.0, _jpeg(100))
    f = buf.get(1)
    assert f is not None and f.nbytes == 100
    assert len(buf) == 1


def test_evicts_by_bytes_oldest_first():
    buf = StreamRingBuffer(max_seconds=10_000, max_bytes=1024)
    buf.push(1, 1.0, _jpeg(400))
    buf.push(2, 2.0, _jpeg(400))
    evicted = buf.push(3, 3.0, _jpeg(400))
    assert [f.frame_idx for f in evicted] == [1]
    assert buf.get(1) is None
    assert buf.get(2) is not None and buf.get(3) is not None


def test_evicts_by_time_window():
    buf = StreamRingBuffer(max_seconds=5, max_bytes=1_000_000)
    buf.push(1, 0.0, _jpeg(10))
    buf.push(2, 10.0, _jpeg(10))
    assert buf.get(1) is None
    assert buf.get(2) is not None


def test_pinned_frame_survives_byte_pressure():
    buf = StreamRingBuffer(max_seconds=10_000, max_bytes=1024)
    buf.push(1, 1.0, _jpeg(800))
    assert buf.pin(1)
    buf.push(2, 2.0, _jpeg(800))
    assert buf.get(1) is not None, "un candidato fijado no debe desalojarse"
    assert buf.stats()["overflow_events"] >= 1
    assert buf.stats()["over_capacity"] is True


def test_all_pinned_reports_overflow_without_crash():
    buf = StreamRingBuffer(max_seconds=10_000, max_bytes=1024)
    buf.push(1, 1.0, _jpeg(800))
    buf.pin(1)
    buf.push(2, 2.0, _jpeg(800))
    buf.pin(2)
    st = buf.stats()
    assert st["pinned"] == 2
    assert st["overflow_events"] >= 1


def test_unpin_allows_eviction():
    buf = StreamRingBuffer(max_seconds=10_000, max_bytes=1024)
    buf.push(1, 1.0, _jpeg(800))
    buf.pin(1)
    buf.unpin(1)
    evicted = buf.push(2, 2.0, _jpeg(800))
    assert [f.frame_idx for f in evicted] == [1]


def test_same_index_overwrites_and_accounts_bytes():
    buf = StreamRingBuffer(max_seconds=10_000, max_bytes=10_000)
    buf.push(1, 1.0, _jpeg(100))
    buf.push(1, 1.0, _jpeg(40))
    assert len(buf) == 1
    assert buf.stats()["bytes"] == 40


def test_frames_between_is_order_independent():
    buf = StreamRingBuffer(max_seconds=100, max_bytes=10_000)
    for i in range(5):
        buf.push(i, float(i), _jpeg(10))
    assert [f.frame_idx for f in buf.frames_between(3.0, 1.0)] == [1, 2, 3]


def test_clear_returns_count():
    buf = StreamRingBuffer()
    buf.push(1, 1.0, _jpeg(10))
    buf.push(2, 2.0, _jpeg(10))
    assert buf.clear() == 2
    assert len(buf) == 0
    assert buf.stats()["bytes"] == 0


def test_stats_empty_buffer():
    st = StreamRingBuffer().stats()
    assert st["frames"] == 0
    assert st["bytes"] == 0
    assert st["oldest_ts"] == 0.0
