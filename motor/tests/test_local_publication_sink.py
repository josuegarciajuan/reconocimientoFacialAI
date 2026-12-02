"""Tests del sink de publicación local idempotente."""
from __future__ import annotations

from motor.local_publication_sink import PublicationSink


def _decision(key="k1", gen="g1", **kw):
    d = {"key": key, "generation": gen, "event_id": "evt", "camera_id": "17",
         "verdict": "match", "person": "P1"}
    d.update(kw)
    return d


def test_apply_once(tmp_path):
    calls = []
    sink = PublicationSink(str(tmp_path / "l.jsonl"), calls.append, "g1")
    assert sink.apply(_decision()) == PublicationSink.STATUS_APPLIED
    assert len(calls) == 1
    assert sink.stats()["applied"] == 1


def test_duplicate_is_not_republished(tmp_path):
    calls = []
    sink = PublicationSink(str(tmp_path / "l.jsonl"), calls.append, "g1")
    sink.apply(_decision())
    assert sink.apply(_decision()) == PublicationSink.STATUS_DUPLICATE
    assert len(calls) == 1


def test_generation_mismatch_rejected(tmp_path):
    calls = []
    sink = PublicationSink(str(tmp_path / "l.jsonl"), calls.append, "g1")
    assert sink.apply(_decision(gen="g0")) == PublicationSink.STATUS_REJECTED
    assert calls == []


def test_publisher_error_is_retryable(tmp_path):
    state = {"fail": True, "calls": 0}

    def pub(_d):
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("bd caída")

    sink = PublicationSink(str(tmp_path / "l.jsonl"), pub, "g1")
    assert sink.apply(_decision()) == PublicationSink.STATUS_ERROR
    state["fail"] = False
    assert sink.apply(_decision()) == PublicationSink.STATUS_APPLIED
    assert state["calls"] == 2


def test_ledger_persists_across_instances(tmp_path):
    path = str(tmp_path / "l.jsonl")
    sink1 = PublicationSink(path, lambda d: None, "g1")
    sink1.apply(_decision())
    sink2 = PublicationSink(path, lambda d: None, "g1")
    assert sink2.apply(_decision()) == PublicationSink.STATUS_DUPLICATE


def test_empty_key_is_error(tmp_path):
    sink = PublicationSink(str(tmp_path / "l.jsonl"), lambda d: None, "g1")
    assert sink.apply({"generation": "g1"}) == PublicationSink.STATUS_ERROR
