"""RF V4.2/Q01 — retención automática del spool y rechazo honesto de _persist.

Escenarios aislados (tmp_path): nunca tocan el disco real de producción.
"""
from __future__ import annotations

import fcntl
import json

from motor.core.evidence_spool import EvidenceSpool, NullSpool
from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import (
    EvidencePacket,
    FrameCandidate,
    InstanceRef,
)
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_service import StreamSupervisor


def _packet(pid="pkt1", event_id="evt1", created_at=1010.0) -> EvidencePacket:
    c = FrameCandidate(
        candidate_id=f"{event_id}:c0", event_id=event_id, local_id=1,
        camera_id="17", frame_idx=10, frame_ts=1000.0, bucket_idx=0,
    )
    return EvidencePacket(
        packet_id=pid, event_id=event_id,
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=1, camera_id="17", generation="g1",
        started_at=1000.0, ended_at=1010.0, candidates=[c], files={},
        config_hash="h", reasons=("face",), created_at=created_at,
    )


def _jpeg(n: int = 100) -> bytes:
    return b"\xff\xd8" + b"x" * n + b"\xff\xd9"


def _write(spool, idx, created_at):
    p = _packet(f"p{idx}", f"evt{idx}", created_at=created_at)
    path = spool.write_packet(p, {p.candidates[0].candidate_id: _jpeg()})
    assert path is not None
    return path


def test_retencion_borra_solo_pending_antiguo(tmp_path):
    spool = EvidenceSpool(tmp_path)
    now = 1_800_000_000.0
    viejo1 = _write(spool, 1, now - 30 * 3600)
    viejo2 = _write(spool, 2, now - 25 * 3600)
    nuevo = _write(spool, 3, now - 2 * 3600)
    assert spool.stats().pending == 3

    removed = spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now)
    assert removed == 2
    assert not viejo1.exists() and not viejo2.exists()
    assert nuevo.exists()
    st = spool.stats()
    assert st.pending == 1
    assert st.expired_retention == 2
    # Contador coherente con el árbol (reconcile no descubre diferencias).
    reb = spool.reconcile()
    assert reb.pending == 1
    assert spool.stats().bytes_total == reb.bytes_total


def test_retencion_respeta_edad_limite(tmp_path):
    spool = EvidenceSpool(tmp_path)
    now = 1_800_000_000.0
    justo = _write(spool, 1, now - 24 * 3600 + 60)
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 0
    assert justo.exists()


def test_retencion_un_solo_proceso_con_lock(tmp_path):
    spool = EvidenceSpool(tmp_path)
    now = 1_800_000_000.0
    p = _write(spool, 1, now - 48 * 3600)
    lock = open(spool._meta_path("retention.lock"), "a+", encoding="utf-8")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Otro proceso tiene el lock: este no borra ni espera.
        assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 0
        assert p.exists()
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 1
    assert not p.exists()


def test_retencion_coste_acotado_por_ejecucion(tmp_path):
    spool = EvidenceSpool(tmp_path, )
    spool.retention_max_per_run = 2
    now = 1_800_000_000.0
    for i in range(5):
        _write(spool, i, now - 48 * 3600)
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 2
    assert spool.stats().pending == 3
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 2
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 1
    st = spool.stats()
    assert st.pending == 0 and st.expired_retention == 5


def test_retencion_no_toca_claimed_aplicado_dead_letter(tmp_path):
    spool = EvidenceSpool(tmp_path)
    now = 1_800_000_000.0
    pid = "p1"
    _write(spool, 1, now - 72 * 3600)
    assert spool.claim(pid) is not None
    assert spool.cleanup_pending_expired(max_age_s=24 * 3600, now=now) == 0
    assert spool.stats().claimed == 1


class _FakeWorker:
    def __init__(self, buf):
        self.buffer = buf
        self.released = []

    def release_candidate(self, cand):
        self.released.append(cand.candidate_id)
        self.buffer.unpin(cand.frame_idx)


def _cand(cid, frame_idx=0, priority=1):
    return FrameCandidate(
        candidate_id=cid, event_id="evt", local_id=1, camera_id="17",
        frame_idx=frame_idx, frame_ts=1000.0 + frame_idx, bucket_idx=0,
        priority=priority,
    )


def test_persist_rechazado_por_cuota_no_marca_persistido(tmp_path):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    buf.push(0, 1000.0, b"j" * 50)
    buf.push(1, 1001.0, b"j" * 50)
    worker = _FakeWorker(buf)
    # Cuota mínima: la primera escritura del paquete ya se rechaza.
    spool = EvidenceSpool(tmp_path, max_bytes=1024)
    broker = CandidateBroker(max_items=1, max_per_camera=10, clock=lambda: 1000.0)
    sup = StreamSupervisor(spool=spool, broker=broker, generation="g1",
                           release=worker.release_candidate)
    first = _cand("a", 0)
    second = _cand("b", 1, priority=3)
    buf.pin(0)
    buf.pin(1)
    sup.submit(worker, first)
    assert sup.submit(worker, second) == SubmitResult.FULL
    assert "b" in worker.released
    assert spool.stats().pending == 0
    assert sup.spool_rejected == 1
    assert sup.spool_rejected_reasons.get("quota_llena") == 1
    # No se marcó como persistido: un reintento vuelve a intentar escribir.
    assert "b" not in sup._persisted
    stats = sup.stats()
    assert stats["spool_rejected"] == 1
    assert stats["spool_rejected_reasons"] == {"quota_llena": 1}


def test_persist_ok_marca_persistido_y_devuelve_paquete(tmp_path):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    buf.push(0, 1000.0, b"j" * 50)
    worker = _FakeWorker(buf)
    spool = EvidenceSpool(tmp_path)
    broker = CandidateBroker(max_items=1, max_per_camera=10, clock=lambda: 1000.0)
    sup = StreamSupervisor(spool=spool, broker=broker, generation="g1",
                           release=worker.release_candidate)
    c = _cand("b", 0, priority=3)
    buf.pin(0)
    pkt = sup._persist(worker, [c], "evt", ())
    assert pkt is not None
    assert spool.stats().pending == 1
    assert "b" in sup._persisted


def test_nullspool_sombra_sigue_deduplicando(tmp_path):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    buf.push(0, 1000.0, b"j" * 50)
    worker = _FakeWorker(buf)
    broker = CandidateBroker(max_items=10, max_per_camera=10, clock=lambda: 1000.0)
    sup = StreamSupervisor(spool=NullSpool(), broker=broker, generation="g1",
                           release=worker.release_candidate)
    c = _cand("b", 0)
    buf.pin(0)
    pkt = sup._persist(worker, [c], "evt", ())
    assert pkt is not None
    assert sup.spool_rejected == 0
    assert "b" in sup._persisted
