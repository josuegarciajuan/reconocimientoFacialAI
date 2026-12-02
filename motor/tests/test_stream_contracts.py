"""Tests de los contratos nuevos del pipeline de stream."""
from __future__ import annotations

from motor.core.pipeline_contracts import (
    CandidatePriority,
    EvidencePacket,
    EventReason,
    FrameCandidate,
    InstanceRef,
)


def _cand(**kw) -> FrameCandidate:
    base = dict(
        candidate_id="evt:c0",
        event_id="evt",
        local_id=1,
        camera_id="17",
        frame_idx=42,
        frame_ts=1000.5,
        bucket_idx=1,
        quality=0.7,
        motion_ratio=0.2,
        priority=int(CandidatePriority.NEW_EVENT),
        keep_evidence=False,
        reasons=("motion",),
    )
    base.update(kw)
    return FrameCandidate(**base)


def test_frame_candidate_roundtrip():
    c = _cand()
    d = c.to_dict()
    assert d["reasons"] == ["motion"]
    back = FrameCandidate.from_dict(d)
    assert back == c


def test_frame_candidate_tuple_reasons():
    c = _cand(reasons=("face", "alarm"))
    assert isinstance(c.reasons, tuple)
    assert FrameCandidate.from_dict(c.to_dict()).reasons == ("face", "alarm")


def test_evidence_packet_roundtrip():
    c = _cand()
    p = EvidencePacket(
        packet_id="pkt",
        event_id="evt",
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=1,
        camera_id="17",
        generation="g1",
        started_at=1000.0,
        ended_at=1010.0,
        candidates=[c],
        files={"evt:c0": "motor/stream_spool/evt/c0.jpg"},
        config_hash="abc",
        reasons=("face",),
        created_at=1010.5,
    )
    back = EvidencePacket.from_dict(p.to_dict())
    assert back.packet_id == "pkt"
    assert back.candidates == [c]
    assert back.files["evt:c0"].endswith("c0.jpg")
    assert back.reasons == ("face",)
    assert back.state == "pending"


def test_enum_values_are_stable():
    assert EventReason.MOTION.value == "motion"
    assert EventReason.ALARM.value == "alarm"
    assert int(CandidatePriority.ALARM) == 0
    assert int(CandidatePriority.BACKGROUND) == 4


def test_from_dict_tolerates_missing_optionals():
    minimal = {
        "candidate_id": "e:c1",
        "event_id": "e",
        "local_id": 2,
        "camera_id": "24",
        "frame_idx": 5,
        "frame_ts": 10.0,
        "bucket_idx": 0,
    }
    c = FrameCandidate.from_dict(minimal)
    assert c.quality == 0.0
    assert c.keep_evidence is False
    assert c.reasons == ()
    assert c.priority == int(CandidatePriority.NEW_EVENT)
