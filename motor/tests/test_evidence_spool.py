"""Tests del spool durable de evidencia (JPEG + metadatos, nunca vídeo)."""
from __future__ import annotations

import os

from motor.core.evidence_spool import EvidenceSpool
from motor.core.pipeline_contracts import EvidencePacket, FrameCandidate, InstanceRef


def _packet(packet_id="pkt1", event_id="evt1", created_at=1010.0) -> EvidencePacket:
    c = FrameCandidate(
        candidate_id=f"{event_id}:c0",
        event_id=event_id,
        local_id=1,
        camera_id="17",
        frame_idx=10,
        frame_ts=1000.0,
        bucket_idx=0,
    )
    return EvidencePacket(
        packet_id=packet_id,
        event_id=event_id,
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=1,
        camera_id="17",
        generation="g1",
        started_at=1000.0,
        ended_at=1010.0,
        candidates=[c],
        files={},
        config_hash="h",
        reasons=("face",),
        created_at=created_at,
    )


def _jpegs(packet) -> dict[str, bytes]:
    return {c.candidate_id: b"\xff\xd8fakejpeg\xff\xd9" for c in packet.candidates}


def test_write_creates_pending_and_verifies(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    d = spool.write_packet(p, _jpegs(p))
    assert d.is_dir()
    assert (d / "manifest.json").is_file()
    assert spool.verify(d) == []
    packet, checksums = spool.read_packet(d)
    assert packet.packet_id == "pkt1"
    assert len(checksums) == 1


def test_write_is_idempotent(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    d1 = spool.write_packet(p, _jpegs(p))
    d2 = spool.write_packet(p, _jpegs(p))
    assert d1 == d2
    assert len(list((d1).glob("*.jpg"))) == 1


def test_verify_detects_tampering_and_missing(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    d = spool.write_packet(p, _jpegs(p))
    jpg = next(d.glob("*.jpg"))
    jpg.write_bytes(b"corrupto")
    assert any("checksum" in x for x in spool.verify(d))
    jpg.unlink()
    assert any("falta" in x for x in spool.verify(d))


def test_claim_complete_transitions(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    d = spool.write_packet(p, _jpegs(p))
    claimed = spool.claim("pkt1")
    assert claimed is not None and claimed.is_dir()
    assert not d.exists()
    applied = spool.complete("pkt1")
    assert applied is not None and applied.is_dir()
    st = spool.stats()
    assert st.pending == 0 and st.claimed == 0 and st.applied == 1


def test_fail_moves_to_dead_letter_with_reason(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    spool.write_packet(p, _jpegs(p))
    dest = spool.fail("pkt1", "modelo caído")
    assert dest is not None
    assert (dest / "reason.txt").read_text(encoding="utf-8") == "modelo caído"
    assert spool.stats().dead_letter == 1


def test_list_pending_sorted_by_created_at(tmp_path):
    spool = EvidenceSpool(tmp_path)
    a = _packet("pktA", "evtA", created_at=1010.0)
    b = _packet("pktB", "evtB", created_at=1020.0)
    spool.write_packet(b, _jpegs(b))
    spool.write_packet(a, _jpegs(a))
    order = [pkt.packet_id for _d, pkt in spool.list_pending()]
    assert order == ["pktA", "pktB"]


def test_stats_counts_bytes(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    spool.write_packet(p, _jpegs(p))
    st = spool.stats()
    assert st.pending == 1
    assert st.bytes_total > 0
    assert 0 <= st.usage_pct <= 100


def test_cleanup_applied_by_age(tmp_path):
    spool = EvidenceSpool(tmp_path)
    p = _packet()
    spool.write_packet(p, _jpegs(p))
    applied = spool.complete("pkt1")
    old = 1_000_000.0
    os.utime(applied, (old, old))
    removed = spool.cleanup_applied(max_age_s=3600, now=old + 7200)
    assert removed == 1
    assert spool.stats().applied == 0


def test_claim_missing_returns_none(tmp_path):
    spool = EvidenceSpool(tmp_path)
    assert spool.claim("nope") is None
