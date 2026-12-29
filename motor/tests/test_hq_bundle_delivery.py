"""ACK por lote: no confirmar el padre hasta que todos los miembros terminen."""
from __future__ import annotations

from types import SimpleNamespace

from motor.stream_runner import StreamRunner


class _Service:
    def __init__(self):
        self.calls = []

    def ack_request(self, rid, ok=True, reason=""):
        self.calls.append((rid, ok, reason))


def test_batch_ack_espera_a_todos_los_miembros():
    runner = object.__new__(StreamRunner)
    runner.hq_history_service = _Service()
    runner._hq_history_batches = {"req-1": {"req-1:a": None, "req-1:b": None}}
    runner._on_hq_delivery("req-1", True, "ok", member_id="req-1:a")
    assert runner.hq_history_service.calls == []
    runner._on_hq_delivery("req-1", True, "ok", member_id="req-1:b")
    assert runner.hq_history_service.calls == [("req-1", True, "ok")]


def test_un_miembro_fallido_manda_nack_sin_ack_previo():
    runner = object.__new__(StreamRunner)
    runner.hq_history_service = _Service()
    runner._hq_history_batches = {"req-2": {"req-2:a": None, "req-2:b": None}}
    runner._on_hq_delivery("req-2", True, "ok", member_id="req-2:a")
    runner._on_hq_delivery("req-2", False, "decode_error", member_id="req-2:b")
    assert runner.hq_history_service.calls == [("req-2", False, "decode_error")]


def test_k1_conserva_ack_directo():
    runner = object.__new__(StreamRunner)
    runner.hq_history_service = _Service()
    runner._on_hq_delivery("req-3", True, "ok")
    assert runner.hq_history_service.calls == [("req-3", True, "ok")]
