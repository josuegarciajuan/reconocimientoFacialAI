"""RF V4.1/R01.6 — reconciliación no destructiva del spool histórico."""
from __future__ import annotations

import json
import os

from motor.core.evidence_spool import EvidenceSpool
from motor.core.pipeline_contracts import EvidencePacket, FrameCandidate, InstanceRef
from motor.spool_reconcile import classify_packet, reconcile_history


def _packet(pid, event_id, frame_idx=10, local_id=1) -> EvidencePacket:
    c = FrameCandidate(candidate_id=f"{event_id}:c0", event_id=event_id,
                       local_id=local_id, camera_id="17", frame_idx=frame_idx,
                       frame_ts=1000.0, bucket_idx=0)
    return EvidencePacket(
        packet_id=pid, event_id=event_id,
        instance=InstanceRef(instance="rf", run_generation="g1"),
        local_id=local_id, camera_id="17", generation="g1",
        started_at=1000.0, ended_at=1010.0, candidates=[c], files={},
        config_hash="h", reasons=(), created_at=1000.0)


def _jpegs(p):
    return {c.candidate_id: b"\xff\xd8x\xff\xd9" for c in p.candidates}


def _setup(tmp_path):
    spool_root = tmp_path / "motor" / "stream_spool"
    spool = EvidenceSpool(spool_root)
    return spool, str(tmp_path)


def test_clasifica_y_no_borra(tmp_path):
    spool, root = _setup(tmp_path)
    p = _packet("a1", "evt-1")
    spool.write_packet(p, _jpegs(p))
    # Duplicado lógico (mismo event/cam/frame) con otro packet_id.
    p2 = _packet("a2", "evt-1")
    spool.write_packet(p2, _jpegs(p2))
    # Publicado: aparece en el ledger.
    os.makedirs(os.path.join(root, "motor", "stream_published"), exist_ok=True)
    with open(os.path.join(root, "motor", "stream_published", "1.jsonl"), "w",
              encoding="utf-8") as fh:
        fh.write(json.dumps({"event_id": "evt-1"}) + "\n")
    res = reconcile_history(spool, project_root=root)
    assert res["estado"] == "dry-run"
    assert res["inspeccionados"] == 2
    assert sum(res["categorias"].values()) == 2
    # Nada se ha borrado: siguen los 2 paquetes pendientes.
    assert len(spool._packet_dirs("pending")) == 2


def test_corrupto_e_incompleto(tmp_path):
    spool, root = _setup(tmp_path)
    p = _packet("c1", "evt-c")
    d = spool.write_packet(p, _jpegs(p))
    jpg = next(d.glob("*.jpg"))
    jpg.write_bytes(b"corrupto")  # checksum inválido -> corrupto
    # Paquete incompleto: manifiesto sin jpeg.
    p2 = _packet("i1", "evt-i")
    spool.write_packet(p2, _jpegs(p2))
    d2 = spool.root / "pending" / "1" / "17" / "i1"
    for f in d2.glob("*.jpg"):
        f.unlink()
    res = reconcile_history(spool, project_root=root)
    assert res["categorias"].get("corrupto", 0) == 1
    assert res["categorias"].get("incompleto", 0) == 1


def test_limite_y_offset_reanudable(tmp_path):
    spool, root = _setup(tmp_path)
    for i in range(5):
        p = _packet(f"p{i}", f"evt-{i}", frame_idx=i)
        spool.write_packet(p, _jpegs(p))
    r1 = reconcile_history(spool, project_root=root, limit=2)
    assert r1["inspeccionados"] == 2 and r1["siguiente_offset"] == 2
    r2 = reconcile_history(spool, project_root=root, limit=2,
                           offset=r1["siguiente_offset"])
    assert r2["inspeccionados"] == 2 and r2["siguiente_offset"] == 4


def test_filtro_por_local(tmp_path):
    spool, root = _setup(tmp_path)
    for loc in (1, 3):
        p = _packet(f"p{loc}", f"evt-{loc}", local_id=loc)
        spool.write_packet(p, _jpegs(p))
    res = reconcile_history(spool, project_root=root, local=1)
    assert res["inspeccionados"] == 1
