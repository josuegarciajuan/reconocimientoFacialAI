"""Tests del planificador durable acotado de recuperación."""
from __future__ import annotations

import pytest

from motor.core.recovery_contracts import (
    RecoveryBundle,
    RecoveryMember,
    RecoveryOutcome,
    RecoveryProvenance,
    RecoveryTiming,
    build_decision_key,
    build_member_id,
    build_original_id,
    sha256_bytes,
)
from motor.core.recovery_scheduler import (
    ADMISSION_ADMITTED,
    ADMISSION_DUPLICATE,
    ADMISSION_REJECTED,
    DEFER_PRESUPUESTO_AGOTADO,
    DEFER_SIN_CAPACIDAD,
    DEFER_SIN_PERMISO,
    RecoveryScheduler,
)
from motor.core.recovery_spool import RecoverySpool

JPEG = b"\xff\xd8\xff\xe0synthetic-jpeg-body\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe0synthetic-jpeg-body-2\xff\xd9"


def _bundle(
    bundle_id: str = "bundle-1",
    *,
    camera: str = "17",
    created_at: float = 100.0,
    data: bytes = JPEG,
    local_id: int = 1,
) -> RecoveryBundle:
    prov = RecoveryProvenance(
        instance="rf",
        local_id=local_id,
        camera_id=camera,
        origin_generation="gen-origin-1",
        track_id=f"track-{local_id}",
        event_id=f"evt-{local_id}",
        request_id=f"req-{local_id}",
        revision=1,
    )
    oid = build_original_id(local_id, pts=created_at)
    mid = build_member_id(bundle_id, oid)
    member = RecoveryMember(
        member_id=mid,
        original_id=oid,
        provenance=prov,
        sha256=sha256_bytes(data),
        jpeg_ref=f"{bundle_id}.jpg",
        timing=RecoveryTiming(
            pts=created_at,
            time_base=90000.0,
            source_ts=1000.0 + created_at,
            time_domain="pts",
            uncertainty_s=0.01,
            alignment_method="pts_direct",
        ),
        quality=0.81,
    )
    return RecoveryBundle(
        schema_version=1,
        bundle_id=bundle_id,
        provenance=prov,
        reason="low_det_score",
        members=(member,),
        window_start=created_at,
        window_end=created_at + 1.0,
        selection_version=1,
        processing_generation="proc-gen-1",
        created_at=created_at,
    )


def _jpegs(bundle: RecoveryBundle, data: bytes = JPEG) -> dict[str, bytes]:
    return {m.member_id: data for m in bundle.members}


def _outcome(bundle_id: str) -> RecoveryOutcome:
    return RecoveryOutcome(
        schema_version=1,
        outcome_id=f"out-{bundle_id}",
        bundle_id=bundle_id,
        decision_key=build_decision_key(bundle_id, 0),
        state="resolved_face",
        reason="facial_match",
        person_id="person-1",
    )


def test_admit_dispatch_passthrough_checksum_and_complete_once(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(spool, owner="w1", lease_s=30.0)
    b = _bundle("bundle-pass")
    jpegs = _jpegs(b)

    adm = sched.admit(b, jpegs)
    assert adm.status == ADMISSION_ADMITTED
    assert adm.ok and adm.admitted and not adm.duplicate and not adm.rejected
    assert adm.path is not None

    d = sched.dispatch_one(now=1000.0)
    assert d is not None
    assert d.bundle_id == b.bundle_id
    assert d.owner == "w1"
    assert d.claimed_at == 1000.0
    assert d.lease_expires_at == 1030.0
    # Passthrough íntegro del bundle y de los checksums declarados.
    assert d.bundle == b
    assert d.jpegs == jpegs
    expected_sha = sha256_bytes(JPEG)
    assert d.bundle.members[0].sha256 == expected_sha
    assert d.member_sha256 == ((b.members[0].member_id, expected_sha),)
    got, got_jpegs = spool.read_bundle(b.bundle_id)
    assert got == b and got_jpegs == jpegs

    # Exactamente una vez: no hay segundo despacho del mismo bundle.
    assert sched.dispatch_one(now=1001.0) is None
    assert sched.stats(now=1001.0).dispatched_total == 1

    outcome = _outcome(b.bundle_id)
    path = sched.complete(d, outcome=outcome, now=1002.0)
    assert path is not None
    st = sched.stats(now=1002.0)
    assert st.spool.applied == 1
    assert st.spool.claimed == 0
    assert st.completed_total == 1

    # Completar de nuevo es idempotente (mismo destino, sin duplicar).
    path2 = sched.complete(d, outcome=outcome, now=1003.0)
    assert path2 == path
    assert sched.stats(now=1003.0).spool.applied == 1

    # Un jpeg con checksum alterado se rechaza de forma explícita y no se escribe.
    bad = _bundle("bundle-bad")
    bad_adm = sched.admit(bad, _jpegs(bad, data=JPEG2))
    assert bad_adm.status == ADMISSION_REJECTED
    assert "checksum" in bad_adm.reason
    assert spool.stats(now=1003.0).pending == 0


def test_permission_false_preserves_bundle_then_dispatches_exactly_once(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    allow = {"value": False}
    sched = RecoveryScheduler(
        spool,
        owner="w1",
        permission_fn=lambda _ctx: allow["value"],
        lease_s=30.0,
    )
    b = _bundle("bundle-perm")
    assert sched.admit(b, _jpegs(b)).admitted

    assert sched.dispatch_one(now=1000.0) is None
    st = sched.stats(now=1000.0)
    assert st.spool.pending == 1
    assert st.spool.prepared == 0
    assert st.spool.claimed == 0
    assert st.defer_reasons.get(DEFER_SIN_PERMISO) == 1
    assert st.last_defer_reason == DEFER_SIN_PERMISO
    assert spool.read_manifest(b.bundle_id) == b

    allow["value"] = True
    d = sched.dispatch_one(now=1001.0)
    assert d is not None and d.bundle_id == b.bundle_id
    assert sched.dispatch_one(now=1002.0) is None
    st = sched.stats(now=1002.0)
    assert st.dispatched_total == 1
    assert st.spool.claimed == 1
    assert st.spool.pending == 0


def test_two_workers_do_not_steal_same_evidence(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    w1 = RecoveryScheduler(spool, owner="worker-1", max_inflight=10, lease_s=30.0)
    w2 = RecoveryScheduler(spool, owner="worker-2", max_inflight=10, lease_s=30.0)
    b = _bundle("bundle-shared")
    assert w1.admit(b, _jpegs(b)).admitted

    d1 = w1.dispatch_one(now=1000.0)
    assert d1 is not None and d1.owner == "worker-1"
    d2 = w2.dispatch_one(now=1000.0)
    assert d2 is None
    st2 = w2.stats(now=1000.0)
    assert st2.spool.claimed == 1
    assert st2.dispatched_total == 0
    assert st2.spool.pending == 0
    assert st2.spool.prepared == 0


def test_expired_lease_is_reclaimable_after_recovery(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    w1 = RecoveryScheduler(spool, owner="worker-1", lease_s=10.0, max_inflight=5)
    w2 = RecoveryScheduler(spool, owner="worker-2", lease_s=10.0, max_inflight=5)
    b = _bundle("bundle-lease")
    assert w1.admit(b, _jpegs(b)).admitted

    d1 = w1.dispatch_one(now=2000.0)
    assert d1 is not None and d1.owner == "worker-1"

    # Lease vigente: el segundo worker no puede reclamarlo.
    assert w2.dispatch_one(now=2005.0) is None
    assert w2.stats(now=2005.0).spool.claimed == 1

    # Lease vencido: se recupera a pending y otro owner lo reclama.
    assert w2.recover_orphans(now=2011.0) == 1
    d2 = w2.dispatch_one(now=2011.0)
    assert d2 is not None
    assert d2.bundle_id == b.bundle_id
    assert d2.owner == "worker-2"
    assert d2.claimed_at == 2011.0
    assert d2.lease_expires_at == 2021.0
    st = w2.stats(now=2011.0)
    assert st.spool.claimed == 1
    assert st.recovered_claims_total == 1


def test_quota_and_oversize_are_rejected_explicitly(tmp_path):
    tiny = RecoverySpool(tmp_path / "spool-tiny", max_bytes=1)
    sched_tiny = RecoveryScheduler(tiny)
    b = _bundle("bundle-quota")
    adm = sched_tiny.admit(b, _jpegs(b))
    assert adm.status == ADMISSION_REJECTED
    assert not adm.ok
    assert adm.reason == "quota_llena"
    assert adm.path is None
    st = sched_tiny.stats(now=1000.0)
    assert st.spool.pending == 0
    assert st.spool.rejected == 1
    assert st.spool.last_reject_reason == "quota_llena"
    assert st.rejected_admissions == 1

    normal = RecoverySpool(tmp_path / "spool-normal")
    sched_small = RecoveryScheduler(normal, max_bundle_bytes=1)
    adm2 = sched_small.admit(b, _jpegs(b))
    assert adm2.status == ADMISSION_REJECTED
    assert adm2.reason == "bundle_bytes_excedido"
    assert normal.stats(now=1000.0).pending == 0


def test_duplicate_bundle_is_idempotent_and_conflict_is_rejected(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(spool)
    b = _bundle("bundle-dup")
    assert sched.admit(b, _jpegs(b)).status == ADMISSION_ADMITTED

    dup = sched.admit(b, _jpegs(b))
    assert dup.status == ADMISSION_DUPLICATE
    assert dup.ok and dup.duplicate and not dup.admitted
    assert dup.reason == "duplicado"
    st = sched.stats(now=1000.0)
    assert st.spool.pending == 1
    assert st.duplicate_admissions == 1

    conflict = _bundle("bundle-dup", data=JPEG2)
    bad = sched.admit(conflict, _jpegs(conflict, data=JPEG2))
    assert bad.status == ADMISSION_REJECTED
    assert bad.reason == "bundle_id_duplicado_distinto"
    st = sched.stats(now=1000.0)
    assert st.spool.pending == 1
    assert st.rejected_admissions == 1


def test_budget_per_window_defers_and_then_allows(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(
        spool,
        owner="w1",
        max_executions_per_window=1,
        window_s=10.0,
        max_inflight=5,
        lease_s=60.0,
    )
    b1 = _bundle("bundle-b1", local_id=1, created_at=100.0)
    b2 = _bundle("bundle-b2", local_id=2, created_at=101.0)
    assert sched.admit(b1, _jpegs(b1)).admitted
    assert sched.admit(b2, _jpegs(b2)).admitted

    first = sched.dispatch_available(now=1000.0)
    assert [d.bundle_id for d in first] == ["bundle-b1"]
    st = sched.stats(now=1000.0)
    assert st.budget_used == 1
    assert st.budget_remaining == 0
    assert st.defer_reasons.get(DEFER_PRESUPUESTO_AGOTADO) == 1
    assert st.last_defer_reason == DEFER_PRESUPUESTO_AGOTADO

    # Dentro de la ventana sigue bloqueado.
    assert sched.dispatch_available(now=1009.0) == []
    # Al expirar la ventana se permite el siguiente.
    second = sched.dispatch_available(now=1010.0)
    assert [d.bundle_id for d in second] == ["bundle-b2"]
    st = sched.stats(now=1010.0)
    assert st.budget_used == 1
    assert st.dispatched_total == 2


def test_capacity_defer_preserves_and_resumes_after_complete(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(
        spool, owner="w1", max_inflight=1, lease_s=30.0
    )
    b1 = _bundle("bundle-c1", local_id=1, created_at=100.0)
    b2 = _bundle("bundle-c2", local_id=2, created_at=101.0)
    assert sched.admit(b1, _jpegs(b1)).admitted
    assert sched.admit(b2, _jpegs(b2)).admitted

    got = sched.dispatch_available(now=1000.0)
    assert len(got) == 1
    d1 = got[0]
    assert sched.stats(now=1000.0).defer_reasons.get(DEFER_SIN_CAPACIDAD) == 1
    assert sched.dispatch_available(now=1001.0) == []
    assert sched.stats(now=1001.0).spool.pending == 1

    assert sched.complete(d1, now=1002.0) is not None
    got2 = sched.dispatch_available(now=1003.0)
    assert len(got2) == 1
    assert got2[0].bundle_id == "bundle-c2"


def test_fairness_round_robin_by_camera_and_age(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(
        spool, owner="w1", max_inflight=5, lease_s=30.0
    )
    entries = [
        _bundle("bundle-a-old", camera="cam-a", local_id=1, created_at=100.0),
        _bundle("bundle-a-mid", camera="cam-a", local_id=2, created_at=150.0),
        _bundle("bundle-b", camera="cam-b", local_id=3, created_at=200.0),
    ]
    for b in entries:
        assert sched.admit(b, _jpegs(b)).admitted

    got = sched.dispatch_available(now=1000.0)
    assert [d.bundle_id for d in got] == [
        "bundle-a-old",
        "bundle-b",
        "bundle-a-mid",
    ]
    assert [d.camera_id for d in got] == ["cam-a", "cam-b", "cam-a"]


def test_fairness_no_starvation_with_single_slot(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(spool, owner="w1", max_inflight=1, lease_s=30.0)
    entries = [
        _bundle("bundle-a-old", camera="cam-a", local_id=1, created_at=100.0),
        _bundle("bundle-a-mid", camera="cam-a", local_id=2, created_at=150.0),
        _bundle("bundle-b", camera="cam-b", local_id=3, created_at=200.0),
    ]
    for b in entries:
        assert sched.admit(b, _jpegs(b)).admitted

    order: list[str] = []
    for i, now in enumerate((500.0, 501.0, 502.0)):
        d = sched.dispatch_one(now=now)
        assert d is not None
        order.append(d.bundle_id)
        assert sched.complete(d, now=now + 0.1) is not None
        assert i < 3

    # La cámara B no espera a que se vacíe la cola de A.
    assert order == ["bundle-a-old", "bundle-b", "bundle-a-mid"]


def test_restart_is_idempotent_and_recovers_orphan_claim(tmp_path):
    root = tmp_path / "spool"
    spool1 = RecoverySpool(root)
    sched1 = RecoveryScheduler(spool1, owner="worker-1", lease_s=5.0)
    b = _bundle("bundle-restart")
    assert sched1.admit(b, _jpegs(b)).admitted
    d1 = sched1.dispatch_one(now=3000.0)
    assert d1 is not None

    # Reinicio: nuevo spool y nuevo worker sobre el mismo root.
    spool2 = RecoverySpool(root)
    sched2 = RecoveryScheduler(spool2, owner="worker-2", lease_s=5.0)
    assert spool2.read_manifest(b.bundle_id) == b
    assert sched2.recover_orphans(now=3001.0) == 0
    assert sched2.stats(now=3001.0).spool.claimed == 1

    # Al vencer el lease, el claim huérfano se recupera y no se duplica.
    assert sched2.recover_orphans(now=3006.0) == 1
    st = sched2.stats(now=3006.0)
    assert st.spool.pending == 1
    assert st.spool.claimed == 0

    dup = sched2.admit(b, _jpegs(b))
    assert dup.status == ADMISSION_DUPLICATE
    assert sched2.stats(now=3006.0).spool.pending == 1

    d2 = sched2.dispatch_one(now=3006.0)
    assert d2 is not None
    assert d2.bundle_id == b.bundle_id
    assert d2.owner == "worker-2"
    assert d2.bundle == b
    assert sched2.dispatch_one(now=3007.0) is None


def test_dead_letter_records_visible_cause(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    sched = RecoveryScheduler(spool, owner="w1", lease_s=30.0)
    b = _bundle("bundle-dead")
    assert sched.admit(b, _jpegs(b)).admitted
    d = sched.dispatch_one(now=1000.0)
    assert d is not None

    path = sched.dead_letter(d, "modelo_no_disponible")
    assert path is not None
    st = sched.stats(now=1001.0)
    assert st.spool.dead_letter == 1
    assert st.dead_lettered_total == 1
    assert (path / "reason.txt").read_text(encoding="utf-8") == "modelo_no_disponible"
