"""Tests del spool durable de bundles de recuperación."""
from __future__ import annotations

import hashlib
import json

import pytest

from motor.core.recovery_contracts import (
    RecoveryBundle,
    RecoveryOutcome,
    RecoveryProvenance,
    RecoveryTiming,
    build_bundle_id,
    build_decision_key,
    build_member_id,
    build_original_id,
    build_origin_key,
    sha256_bytes,
)
from motor.core.recovery_spool import RecoverySpool, RecoverySpoolError

JPEG = b"\xff\xd8\xff\xe0synthetic-jpeg-body\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe0synthetic-jpeg-body-2\xff\xd9"


def _jpeg(tag: bytes) -> bytes:
    return b"\xff\xd8\xff\xe0" + tag + b"\xff\xd9"


def _prov(**kw) -> RecoveryProvenance:
    base = dict(
        instance="rf",
        local_id=1,
        camera_id="17",
        origin_generation="gen-origin-1",
        track_id="track-7",
        event_id="evt-1",
        request_id="req-1",
        revision=1,
    )
    base.update(kw)
    return RecoveryProvenance(**base)


def _bundle(
    bundle_id: str = "bundle-test-1",
    data: bytes = JPEG,
    original_id: str = "orig-1",
    member_key: str = "m1",
    **kw,
) -> RecoveryBundle:
    prov = _prov()
    oid = build_original_id(1, pts=12.5) if original_id == "orig-1" else original_id
    mid = build_member_id(bundle_id, oid)
    from motor.core.recovery_contracts import RecoveryMember, RecoveryTiming

    member = RecoveryMember(
        member_id=mid,
        original_id=oid,
        provenance=prov,
        sha256=sha256_bytes(data),
        jpeg_ref=f"{member_key}.jpg",
        timing=RecoveryTiming(
            pts=12.5,
            time_base=90000.0,
            source_ts=1000.5,
            time_domain="pts",
            uncertainty_s=0.01,
            alignment_method="pts_direct",
        ),
        quality=0.81,
    )
    base = dict(
        schema_version=1,
        bundle_id=bundle_id,
        provenance=prov,
        reason="low_det_score",
        members=(member,),
        window_start=1000.0,
        window_end=1001.0,
        selection_version=1,
        processing_generation="proc-gen-1",
        created_at=1700000000.0,
    )
    base.update(kw)
    return RecoveryBundle(**base)


def _jpegs(bundle: RecoveryBundle, data: bytes = JPEG) -> dict[str, bytes]:
    return {m.member_id: data for m in bundle.members}


def _outcome(bundle_id: str, state: str = "pending", **kw) -> RecoveryOutcome:
    base = dict(
        schema_version=1,
        outcome_id=f"out-{bundle_id}",
        bundle_id=bundle_id,
        decision_key=build_decision_key(bundle_id, 0),
        state=state,
        reason="facial_match" if state == "resolved_face" else "motivo",
    )
    if state == "resolved_face":
        base["person_id"] = "person-1"
    base.update(kw)
    return RecoveryOutcome(**base)


def test_roundtrip_write_read_verify_and_stats(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    d = spool.write_bundle(b, _jpegs(b))
    assert d is not None and d.is_dir()
    assert (d / "manifest.json").is_file()
    assert spool.verify(b.bundle_id) == []
    manifest = spool.read_manifest(b.bundle_id)
    assert manifest == b
    got_bundle, jpegs = spool.read_bundle(b.bundle_id)
    assert got_bundle == b
    assert jpegs == _jpegs(b)
    st = spool.stats()
    assert st.pending == 1
    assert st.bytes_total > 0
    assert st.rejected == 0
    assert 0.0 <= st.usage_pct <= 100.0


def test_quota_rejection_is_explicit_and_creates_nothing(tmp_path):
    spool = RecoverySpool(tmp_path / "spool", max_bytes=1)
    b = _bundle()
    assert spool.write_bundle(b, _jpegs(b)) is None
    st = spool.stats()
    assert st.pending == 0
    assert st.bytes_total == 0
    assert st.rejected == 1
    assert st.last_reject_reason == "quota_llena"
    assert list((tmp_path / "spool" / "pending").iterdir()) == []
    with pytest.raises(RecoverySpoolError):
        spool.read_bundle(b.bundle_id)


def test_disk_reserve_rejection(tmp_path):
    spool = RecoverySpool(tmp_path / "spool", disk_reserve_gb=1e9)
    b = _bundle()
    assert spool.write_bundle(b, _jpegs(b)) is None
    st = spool.stats()
    assert st.pending == 0 and st.rejected == 1
    assert st.last_reject_reason == "reserva_disco"


def test_checksum_mismatch_rejected_without_persisting(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    wrong = {m.member_id: JPEG2 for m in b.members}
    with pytest.raises(RecoverySpoolError):
        spool.write_bundle(b, wrong)
    assert spool.stats().pending == 0
    assert spool.stats().bytes_total == 0


def test_video_or_non_jpeg_bytes_rejected(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    video = b"\x00\x00\x00\x18ftypmp42video"
    b = _bundle(data=video)
    with pytest.raises(RecoverySpoolError):
        spool.write_bundle(b, _jpegs(b, video))
    assert spool.stats().pending == 0
    # Claves extra o faltantes tampoco se aceptan.
    b2 = _bundle(bundle_id="bundle-extra")
    with pytest.raises(RecoverySpoolError):
        spool.write_bundle(b2, {"otro": JPEG})


def test_corruption_detected_and_read_raises(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    d = spool.write_bundle(b, _jpegs(b))
    assert d is not None
    jpg = next(d.glob("*.jpg"))
    jpg.write_bytes(b"\xff\xd8corrupto\xff\xd9")
    problems = spool.verify(b.bundle_id)
    assert any("checksum" in p for p in problems)
    with pytest.raises(RecoverySpoolError):
        spool.read_bundle(b.bundle_id)
    jpg.unlink()
    assert any("falta" in p for p in spool.verify(b.bundle_id))

    b2 = _bundle(bundle_id="bundle-corrupt-manifest")
    d2 = spool.write_bundle(b2, _jpegs(b2))
    assert d2 is not None
    (d2 / "manifest.json").write_text("{no-json", encoding="utf-8")
    assert "manifest ilegible" in spool.verify(b2.bundle_id)
    with pytest.raises(RecoverySpoolError):
        spool.read_bundle(b2.bundle_id)


def test_path_traversal_and_invalid_ids_rejected(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    for bad in ("../../etc/passwd", "/etc/passwd", "a/b", "a\\b", "..", ".hidden"):
        with pytest.raises(RecoverySpoolError):
            spool.read_bundle(bad)
        with pytest.raises(RecoverySpoolError):
            spool.claim(bad, "worker-1")
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    with pytest.raises(RecoverySpoolError):
        spool.claim(b.bundle_id, "")
    # Nada se creó fuera del root.
    assert not (tmp_path / "etc").exists()


def test_claim_lease_owner_and_complete_flow(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    prepared = spool.prepare(b.bundle_id)
    assert prepared is not None and prepared.parent.name == "prepared"
    assert spool.prepare(b.bundle_id) == prepared  # idempotente

    claimed = spool.claim(b.bundle_id, "worker-A", lease_s=10.0, now=100.0)
    assert claimed is not None and claimed.parent.name == "claimed"
    claim = json.loads((claimed / "claim.json").read_text(encoding="utf-8"))
    assert claim["owner"] == "worker-A"
    assert claim["lease_expires_at"] == pytest.approx(110.0)
    # Mismo dueño dentro del lease es idempotente; otro dueño no puede.
    assert spool.claim(b.bundle_id, "worker-A", lease_s=10.0, now=101.0) == claimed
    assert spool.claim(b.bundle_id, "worker-B", lease_s=10.0, now=101.0) is None
    # Renovación.
    assert spool.renew_claim(b.bundle_id, "worker-A", lease_s=20.0, now=105.0)
    claim2 = json.loads((claimed / "claim.json").read_text(encoding="utf-8"))
    assert claim2["lease_expires_at"] == pytest.approx(125.0)
    with pytest.raises(RecoverySpoolError):
        spool.renew_claim(b.bundle_id, "worker-B", lease_s=20.0, now=105.0)

    outcome = _outcome(b.bundle_id, state="pending")
    waiting = spool.submit_for_application(
        b.bundle_id, "worker-A", outcome, now=106.0
    )
    assert waiting is not None and waiting.parent.name == "waiting_application"
    assert spool.submit_for_application(
        b.bundle_id, "worker-A", outcome, now=107.0
    ) == waiting
    with pytest.raises(RecoverySpoolError):
        spool.complete(b.bundle_id, owner="worker-B")
    applied = spool.complete(b.bundle_id, owner="worker-A")
    assert applied is not None and applied.parent.name == "applied"
    assert spool.complete(b.bundle_id, owner="worker-A") == applied  # idempotente
    st = spool.stats()
    assert st.pending == 0 and st.prepared == 0 and st.claimed == 0
    assert st.waiting_application == 0 and st.applied == 1


def test_claim_expired_lease_cannot_submit_and_renew_false(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    assert spool.claim(b.bundle_id, "w", lease_s=5.0, now=100.0) is not None
    assert spool.renew_claim(b.bundle_id, "w", lease_s=5.0, now=106.0) is False
    with pytest.raises(RecoverySpoolError):
        spool.submit_for_application(
            b.bundle_id, "w", _outcome(b.bundle_id), now=106.0
        )


def test_fail_moves_to_dead_letter_with_reason(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    claimed = spool.claim(b.bundle_id, "worker-A", now=100.0)
    assert claimed is not None
    with pytest.raises(RecoverySpoolError):
        spool.fail(b.bundle_id, "cuota", owner="worker-B")
    dead = spool.fail(b.bundle_id, "reintentos_agotados", owner="worker-A")
    assert dead is not None and dead.parent.name == "dead_letter"
    assert (dead / "reason.txt").read_text(encoding="utf-8") == "reintentos_agotados"
    assert spool.fail(b.bundle_id, "otra", owner="worker-A") == dead
    st = spool.stats()
    assert st.claimed == 0 and st.dead_letter == 1


def test_orphaned_claim_recovery_after_restart(tmp_path):
    root = tmp_path / "spool"
    spool = RecoverySpool(root)
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    claimed = spool.claim(b.bundle_id, "worker-A", lease_s=10.0, now=100.0)
    assert claimed is not None
    assert (claimed / "claim.json").is_file()

    # Simula reinicio: nueva instancia sobre la misma raíz.
    restarted = RecoverySpool(root)
    assert restarted.recover_orphaned_claims(now=105.0) == 0
    assert restarted.stats().claimed == 1
    assert restarted.recover_orphaned_claims(now=111.0) == 1
    st = restarted.stats()
    assert st.claimed == 0 and st.pending == 1
    assert not (restarted.root / "pending" / hashlib.sha256(
        b.bundle_id.encode("utf-8")).hexdigest() / "claim.json").exists()
    claimed2 = restarted.claim(b.bundle_id, "worker-B", lease_s=30.0, now=112.0)
    assert claimed2 is not None
    assert spool.complete(b.bundle_id, owner="worker-B") is not None


def test_orphaned_claim_without_claim_json_is_recovered(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    claimed = spool.claim(b.bundle_id, "worker-A", lease_s=100.0, now=100.0)
    assert claimed is not None
    (claimed / "claim.json").unlink()
    assert spool.recover_orphaned_claims(now=101.0) == 1
    assert spool.stats().pending == 1


def test_redelivery_idempotent_and_conflict_rejected(tmp_path):
    spool = RecoverySpool(tmp_path / "spool")
    b = _bundle()
    d1 = spool.write_bundle(b, _jpegs(b))
    d2 = spool.write_bundle(b, _jpegs(b))
    assert d1 is not None and d1 == d2
    st = spool.stats()
    assert st.pending == 1
    assert len([p for p in (tmp_path / "spool" / "pending").iterdir()
                if not p.name.startswith(".")]) == 1

    # Mismo bundle_id con otro contenido: conflicto explícito.
    conflict = _bundle(bundle_id=b.bundle_id, data=JPEG2)
    with pytest.raises(RecoverySpoolError):
        spool.write_bundle(conflict, _jpegs(conflict, JPEG2))
    assert spool.stats().pending == 1

    # Tras aplicar, reentrega del mismo bundle no crea otro pending.
    spool.claim(b.bundle_id, "w", now=100.0)
    assert spool.complete(b.bundle_id, owner="w") is not None
    assert spool.write_bundle(b, _jpegs(b)) is not None
    st2 = RecoverySpool(tmp_path / "spool").stats()
    assert st2.applied == 1 and st2.pending == 0


def test_legacy_incomplete_manifest_readable(tmp_path):
    root = tmp_path / "spool"
    spool = RecoverySpool(root)
    b = _bundle()
    raw = b.to_dict()
    # Manifiesto legado: sin versión ni campos opcionales nuevos.
    del raw["schema_version"]
    for key in ("window_start", "window_end", "selection_version",
                "processing_generation", "created_at", "state", "reasons"):
        raw.pop(key, None)
    m0 = raw["members"][0]
    for key in ("timing", "geometry", "quality", "state", "reasons", "sequence"):
        m0.pop(key, None)
    key = hashlib.sha256(b.bundle_id.encode("utf-8")).hexdigest()
    d = root / "pending" / key
    d.mkdir(parents=True)
    (d / m0["jpeg_ref"]).write_bytes(JPEG)
    (d / "manifest.json").write_text(json.dumps(raw), encoding="utf-8")
    assert spool.verify(b.bundle_id) == []
    loaded, jpegs = spool.read_bundle(b.bundle_id)
    assert loaded.schema_version == 1
    assert loaded.members[0].timing.time_domain == "unknown"
    assert list(jpegs.values()) == [JPEG]


def test_stats_reconciles_across_restart(tmp_path):
    root = tmp_path / "spool"
    spool = RecoverySpool(root)
    b = _bundle()
    spool.write_bundle(b, _jpegs(b))
    spool.claim(b.bundle_id, "w", now=100.0)
    spool.complete(b.bundle_id, owner="w")
    restarted = RecoverySpool(root)
    st = restarted.stats(now=200.0)
    assert st.applied == 1 and st.pending == 0
    assert st.bytes_total > 0
    removed = restarted.cleanup_applied(max_age_s=1.0, now=200.0)
    assert removed == 0  # mtime actual > corte
