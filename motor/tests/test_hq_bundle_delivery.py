"""ACK por lote: registrar todos los miembros antes de entregar y cerrar una vez."""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from motor.stream_runner import StreamRunner


class _Service:
    def __init__(self):
        self.calls = []

    def ack_request(self, rid, ok=True, reason=""):
        self.calls.append((rid, ok, reason))


@dataclasses.dataclass
class _HistoryFrame:
    jpeg: bytes = b""
    capture_ts: float = 100.0
    sha256: str = ""
    crop_roi: tuple = ()
    crop_px: tuple = ()
    face_bbox: tuple = ()
    source_size: tuple = ()
    pts: float | None = None
    clock_uncertainty_s: float | None = None
    packet_seq: int | None = None
    keyframe_seq: int | None = None
    association: dict = dataclasses.field(default_factory=dict)
    faces: tuple = ()
    score: float = 0.0
    recovery_members: tuple = ()


def _runner():
    runner = object.__new__(StreamRunner)
    runner.hq_history_service = _Service()
    runner._hq_history_batches = {}
    runner._hq_history_seen = {}
    runner._hq_history_settled = {}
    runner._on_hq_delivery = StreamRunner._on_hq_delivery.__get__(
        runner, StreamRunner)
    return runner


def test_batch_ack_espera_a_todos_los_miembros():
    runner = _runner()
    runner._hq_history_batches = {"req-1": {"req-1:a": None, "req-1:b": None}}
    runner._on_hq_delivery("req-1", True, "ok", member_id="req-1:a")
    assert runner.hq_history_service.calls == []
    runner._on_hq_delivery("req-1", True, "ok", member_id="req-1:b")
    assert runner.hq_history_service.calls == [("req-1", True, "ok")]


def test_un_miembro_fallido_manda_nack_sin_ack_previo():
    runner = _runner()
    runner._hq_history_batches = {"req-2": {"req-2:a": None, "req-2:b": None}}
    runner._on_hq_delivery("req-2", True, "ok", member_id="req-2:a")
    runner._on_hq_delivery("req-2", False, "decode_error", member_id="req-2:b")
    assert runner.hq_history_service.calls == [("req-2", False, "decode_error")]


def test_nack_y_exito_tardio_no_emiten_ack():
    runner = _runner()
    runner._hq_history_batches = {"req-5": {"req-5:a": None, "req-5:b": None}}
    runner._on_hq_delivery("req-5", False, "decode_error", member_id="req-5:a")
    runner._on_hq_delivery("req-5", True, "ok", member_id="req-5:b")
    assert runner.hq_history_service.calls == [("req-5", False, "decode_error")]


def test_nack_libera_miembros_para_reintento():
    runner = _runner()
    runner._hq_history_seen = {"req-6:a": 1.0, "req-6:b": 1.0, "otro:1": 1.0}
    runner._hq_history_batches = {"req-6": {"req-6:a": None, "req-6:b": None}}
    runner._on_hq_delivery("req-6", False, "broker_error", member_id="req-6:a")
    assert "req-6:a" not in runner._hq_history_seen
    assert "req-6:b" not in runner._hq_history_seen
    assert "otro:1" in runner._hq_history_seen


def test_registra_todos_los_miembros_antes_de_entregar():
    runner = _runner()
    frame = _HistoryFrame(
        recovery_members=(
            {"jpeg": b"\xff\xd8a", "sha256": "a", "capture_ts": 1.0},
            {"jpeg": b"\xff\xd8b", "sha256": "b", "capture_ts": 2.0},
        ))
    deliveries = []
    runner._on_hq_history_resolved = lambda pass_req, hist, key: (
        deliveries.append(key),
        runner._on_hq_delivery("req-4", True, "ok", member_id=key),
    )
    StreamRunner._on_hq_history_resolved(
        runner, SimpleNamespace(request_id="req-4"), frame)
    assert deliveries == ["req-4:a", "req-4:b"]
    # Un único ACK del padre, y solo cuando terminaron ambos miembros.
    assert runner.hq_history_service.calls == [("req-4", True, "ok")]


def test_reentrega_tras_ack_no_reprocesa_lote():
    runner = _runner()
    runner._hq_history_settled = {"req-7": True}
    frame = _HistoryFrame(
        recovery_members=(
            {"jpeg": b"\xff\xd8a", "sha256": "a", "capture_ts": 1.0},
        ))
    deliveries = []
    runner._on_hq_history_resolved = lambda *a: deliveries.append(a)
    StreamRunner._on_hq_history_resolved(
        runner, SimpleNamespace(request_id="req-7"), frame)
    assert deliveries == []
    assert runner.hq_history_service.calls == []


def test_k1_conserva_ack_directo():
    runner = _runner()
    runner._on_hq_delivery("req-3", True, "ok")
    assert runner.hq_history_service.calls == [("req-3", True, "ok")]
