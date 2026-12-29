"""Tests de contratos inmutables de recuperación multifotograma."""
from __future__ import annotations

import json

import pytest

from motor.core.recovery_contracts import (
    SCHEMA_VERSION,
    RecoveryBundle,
    RecoveryContractError,
    RecoveryGeometry,
    RecoveryMember,
    RecoveryOutcome,
    RecoveryProvenance,
    RecoveryTiming,
    build_bundle_id,
    build_decision_key,
    build_member_id,
    build_origin_key,
    build_original_id,
    dedupe_members,
    sha256_bytes,
)

JPEG_A = b"\xff\xd8\xff\xe0fake-a\xff\xd9"
JPEG_B = b"\xff\xd8\xff\xe0fake-b\xff\xd9"
SHA_A = sha256_bytes(JPEG_A)
SHA_B = sha256_bytes(JPEG_B)


def _prov(**kw) -> RecoveryProvenance:
    base = dict(
        instance="rf",
        local_id=1,
        camera_id="17",
        origin_generation="gen-origin-1",
        track_id="track-7",
        event_id="evt-1",
        request_id="req-1",
        revision=2,
    )
    base.update(kw)
    return RecoveryProvenance(**base)


def _timing(**kw) -> RecoveryTiming:
    base = dict(
        pts=12.5,
        dts=12.25,
        time_base=90000.0,
        source_ts=1000.5,
        reception_wall_ts=1700000000.5,
        time_domain="pts",
        uncertainty_s=0.01,
        alignment_method="pts_direct",
        reference_ts=1000.0,
    )
    base.update(kw)
    return RecoveryTiming(**base)


def _geometry(**kw) -> RecoveryGeometry:
    base = dict(
        width=640,
        height=360,
        bbox=(0.1, 0.2, 0.5, 0.8),
        bbox_space="normalized",
        ref_width=320,
        ref_height=180,
        ref_bbox=[0.1, 0.2, 0.5, 0.8],
    )
    base.update(kw)
    return RecoveryGeometry(**base)


def _member(
    mid: str = "m1",
    orig: str = "orig-1",
    prov: RecoveryProvenance | None = None,
    sha: str = SHA_A,
    ref: str = "m1.jpg",
    **kw,
) -> RecoveryMember:
    prov = prov or _prov()
    base = dict(
        member_id=mid,
        original_id=orig,
        provenance=prov,
        sha256=sha,
        jpeg_ref=ref,
        timing=_timing(),
        geometry=_geometry(),
        quality=0.82,
        state="selected",
        reasons=("best_quality",),
        sequence=1,
    )
    base.update(kw)
    return RecoveryMember(**base)


def _bundle(members=None, **kw) -> RecoveryBundle:
    prov = _prov()
    members = members if members is not None else [_member(prov=prov)]
    base = dict(
        schema_version=SCHEMA_VERSION,
        bundle_id="bundle-1",
        provenance=prov,
        reason="low_det_score",
        members=tuple(members),
        window_start=1000.0,
        window_end=1001.0,
        selection_version=1,
        processing_generation="gen-proc-2",
        created_at=1700000000.0,
        state="pending",
        reasons=("gray_pending",),
    )
    base.update(kw)
    return RecoveryBundle(**base)


def test_roundtrip_bundle_and_member_json():
    b = _bundle()
    raw = b.to_dict()
    text = json.dumps(raw)
    decoded = RecoveryBundle.from_json(text)
    assert decoded == b
    assert decoded.to_dict() == raw
    assert decoded.members[0].timing.is_demonstrated is True
    assert decoded.members[0].geometry.bbox == (0.1, 0.2, 0.5, 0.8)


def test_roundtrip_outcome_json():
    prov = _prov()
    o = RecoveryOutcome(
        schema_version=SCHEMA_VERSION,
        outcome_id="outcome-1",
        bundle_id="bundle-1",
        decision_key=build_decision_key("bundle-1", 0),
        state="resolved_face",
        reason="facial_match",
        processing_generation="gen-proc-2",
        person_id="person-9",
        consumed_member_ids=(_member(prov=prov).member_id,),
        reasons=("stable",),
        created_at=1700000001.0,
    )
    recovered = RecoveryOutcome.from_json(o.to_json())
    assert recovered == o
    assert recovered.is_terminal is True


def test_stable_ids_are_deterministic_and_scoped():
    a = build_origin_key("rf", 1, "17", "gen1", "track1")
    b = build_origin_key("rf", 1, "17", "gen1", "track1")
    assert a == b
    assert a != build_origin_key("rf", 2, "17", "gen1", "track1")
    assert a != build_origin_key("rf", 1, "18", "gen1", "track1")
    assert a != build_origin_key("rf", 1, "17", "gen2", "track1")
    assert a != build_origin_key("rf", 1, "17", "gen1", "track2")

    bid = build_bundle_id(a, "req-1", 2, 1)
    assert bid == build_bundle_id(a, "req-1", 2, 1)
    assert bid != build_bundle_id(a, "req-1", 3, 1)
    assert bid != build_bundle_id(a, "req-1", 2, 2)

    oid = build_original_id(4, pts=12.5)
    assert oid == build_original_id(4, pts=12.5)
    assert oid != build_original_id(4, pts=12.6)
    assert oid != build_original_id(5, pts=12.5)

    mid = build_member_id(bid, oid)
    assert mid == build_member_id(bid, oid)
    assert mid != build_member_id(bid, build_original_id(5, pts=12.5))

    dk = build_decision_key(bid, 1)
    assert dk != build_decision_key(bid, 2)


def test_provenance_origin_key_component():
    prov = _prov()
    assert prov.origin_key == build_origin_key(
        "rf", 1, "17", "gen-origin-1", "track-7"
    )
    with pytest.raises(RecoveryContractError):
        _prov(camera_id="")
    with pytest.raises(RecoveryContractError):
        _prov(local_id=-1)
    with pytest.raises(RecoveryContractError):
        _prov(revision=-1)


def test_legacy_incomplete_manifest_uses_defaults():
    b = _bundle()
    raw = b.to_dict()
    del raw["schema_version"]
    for key in ("window_start", "window_end", "selection_version",
                "processing_generation", "created_at", "state", "reasons"):
        raw.pop(key, None)
    m0 = raw["members"][0]
    for key in ("timing", "geometry", "quality", "state", "reasons", "sequence"):
        m0.pop(key, None)
    loaded = RecoveryBundle.from_dict(raw)
    assert loaded.schema_version == SCHEMA_VERSION
    assert loaded.state == "pending"
    assert loaded.members[0].timing.time_domain == "unknown"
    assert loaded.members[0].timing.is_demonstrated is False
    assert loaded.members[0].quality == 0.0
    assert loaded.members[0].sequence == 0


def test_incomplete_manifest_missing_required_is_rejected():
    raw = _bundle().to_dict()
    raw["members"][0].pop("sha256")
    with pytest.raises(RecoveryContractError):
        RecoveryBundle.from_dict(raw)
    raw2 = _bundle().to_dict()
    raw2.pop("bundle_id")
    with pytest.raises(RecoveryContractError):
        RecoveryBundle.from_dict(raw2)
    raw3 = _bundle().to_dict()
    raw3["members"] = []
    with pytest.raises(RecoveryContractError):
        RecoveryBundle.from_dict(raw3)


@pytest.mark.parametrize("version", [2, "2", "2.0", 0, -1, "foo", True])
def test_unsupported_schema_version_rejected(version):
    raw = _bundle().to_dict()
    raw["schema_version"] = version
    with pytest.raises(RecoveryContractError):
        RecoveryBundle.from_dict(raw)


def test_string_schema_version_accepted_for_compat():
    raw = _bundle().to_dict()
    raw["schema_version"] = "1.0"
    assert RecoveryBundle.from_dict(raw).schema_version == 1


def test_duplicate_members_deduped_by_original_and_hash():
    prov = _prov()
    m1 = _member("m1", "orig-1", prov=prov, sha=SHA_A, ref="a.jpg", sequence=1)
    m2 = _member("m2", "orig-1", prov=prov, sha=SHA_B, ref="b.jpg", sequence=2)
    m3 = _member("m3", "orig-2", prov=prov, sha=SHA_A, ref="c.jpg", sequence=3)
    m4 = _member("m4", "orig-3", prov=prov, sha=SHA_B, ref="d.jpg", sequence=4)
    deduped = dedupe_members([m1, m2, m3, m4])
    assert [m.member_id for m in deduped] == ["m1", "m4"]
    b = _bundle(members=[m1, m2, m3, m4], provenance=prov)
    assert [m.member_id for m in b.members] == ["m1", "m4"]


def test_duplicate_member_id_with_different_content_rejected():
    prov = _prov()
    m1 = _member("same-id", "orig-1", prov=prov, sha=SHA_A, ref="a.jpg", sequence=1)
    m2 = _member("same-id", "orig-2", prov=prov, sha=SHA_B, ref="b.jpg", sequence=2)
    with pytest.raises(RecoveryContractError):
        dedupe_members([m1, m2])


def test_member_provenance_must_match_bundle():
    prov_a = _prov()
    prov_b = _prov(camera_id="99")
    m = _member("m1", "orig-1", prov=prov_b)
    with pytest.raises(RecoveryContractError):
        _bundle(members=[m], provenance=prov_a)


def test_member_sequence_must_be_increasing_when_used():
    prov = _prov()
    m1 = _member("m1", "o1", prov=prov, sha=SHA_A, ref="a.jpg", sequence=2)
    m2 = _member("m2", "o2", prov=prov, sha=SHA_B, ref="b.jpg", sequence=1)
    with pytest.raises(RecoveryContractError):
        _bundle(members=[m1, m2], provenance=prov)


@pytest.mark.parametrize(
    "ref",
    ["../evil.jpg", "/abs.jpg", "sub/evil.jpg", "evil.mp4", "video.h264", "a.png", ""],
)
def test_jpeg_ref_rejects_traversal_and_video(ref):
    with pytest.raises(RecoveryContractError):
        _member("m1", "o1", ref=ref)


@pytest.mark.parametrize("bad_sha", ["", "abc", "A" * 64, "g" * 64])
def test_sha256_validation(bad_sha):
    with pytest.raises(RecoveryContractError):
        _member("m1", "o1", sha=bad_sha)


def test_timing_unknown_cannot_be_demonstrated():
    with pytest.raises(RecoveryContractError):
        RecoveryTiming(time_domain="unknown", alignment_method="pts_direct")
    assert RecoveryTiming().is_demonstrated is False
    assert RecoveryTiming(
        time_domain="reception_wall",
        uncertainty_s=0.05,
        alignment_method="reception_aligned",
    ).is_demonstrated is False


def test_timing_known_domain_requires_uncertainty_and_mono_boot():
    with pytest.raises(RecoveryContractError):
        RecoveryTiming(time_domain="reception_wall", uncertainty_s=None)
    with pytest.raises(RecoveryContractError):
        RecoveryTiming(
            time_domain="reception_mono",
            uncertainty_s=0.0,
            reception_mono_ts=10.0,
        )
    ok = RecoveryTiming(
        time_domain="reception_mono",
        uncertainty_s=0.0,
        reception_mono_ts=10.0,
        monotonic_boot_id="boot-1",
    )
    assert ok.is_demonstrated is False
    with pytest.raises(RecoveryContractError):
        RecoveryTiming(uncertainty_s=-1.0)
    with pytest.raises(RecoveryContractError):
        RecoveryTiming(time_domain="wall_clock_typo")


def test_geometry_validation():
    with pytest.raises(RecoveryContractError):
        RecoveryGeometry(bbox=(0.5, 0.5, 0.2, 0.8))
    with pytest.raises(RecoveryContractError):
        RecoveryGeometry(bbox=(0.0, 0.0, 1.5, 0.5))
    with pytest.raises(RecoveryContractError):
        RecoveryGeometry(bbox_space="pixels", bbox=(0, 0, 10, 10))
    with pytest.raises(RecoveryContractError):
        RecoveryGeometry(width=100, height=100, bbox_space="pixels",
                         bbox=(0, 0, 101, 10))
    with pytest.raises(RecoveryContractError):
        RecoveryGeometry(bbox_space="other")
    ok = RecoveryGeometry(width=100, height=100, bbox_space="pixels",
                          bbox=(0, 0, 100, 100))
    assert ok.width == 100


def test_outcome_state_rules():
    base = dict(
        schema_version=1,
        outcome_id="o1",
        bundle_id="b1",
        decision_key="d1",
        reason="motivo",
    )
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(**base, state="resolved_face")
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(**base, state="contextual_continuity", person_id="p1")
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(**base, state="pending", person_id="p1")
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(
            **base,
            state="pending",
            consumed_member_ids=("m1",),
            pending_member_ids=("m1",),
        )
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(**base, state="pending", consumed_member_ids=("m1", "m1"))
    with pytest.raises(RecoveryContractError):
        RecoveryOutcome(**{**base, "reason": ""}, state="pending")

    pend = RecoveryOutcome(**base, state="pending")
    assert pend.is_terminal is False
    comp = RecoveryOutcome(**base, state="incompatible")
    assert comp.is_terminal is True
    cont = RecoveryOutcome(
        **base,
        state="contextual_continuity",
        person_id="p1",
        anchor_ref="anchor-1",
    )
    assert cont.person_id == "p1"


def test_bundle_rejects_invalid_basic_fields():
    with pytest.raises(RecoveryContractError):
        _bundle(schema_version=99)
    with pytest.raises(RecoveryContractError):
        _bundle(bundle_id="")
    with pytest.raises(RecoveryContractError):
        _bundle(reason="")
    with pytest.raises(RecoveryContractError):
        _bundle(window_start=10.0, window_end=5.0)
    with pytest.raises(RecoveryContractError):
        _bundle(selection_version=0)
    with pytest.raises(RecoveryContractError):
        _bundle(state="inventado")
    with pytest.raises(RecoveryContractError):
        _bundle(members=[])
