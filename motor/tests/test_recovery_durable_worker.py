"""Recuperación durable del worker: procedencia, asociación, reintento y cierre."""
from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService
from motor.core.recovery_contracts import (
    RecoveryBundle, RecoveryGeometry, RecoveryMember, RecoveryProvenance,
    RecoveryTiming, build_bundle_id, build_member_id,
)
from motor.core.recovery_scheduler import RecoveryScheduler
from motor.core.recovery_spool import RecoverySpool
from motor.stream_inference_worker import InferenceWorker


def _cfg():
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_sharpness_normalize = False
    cfg.identity_min_emb_norm = 0.0
    return cfg


class _Store:
    def __init__(self):
        self._encs = {"P1": [np.asarray([1, 0, 0, 0], dtype=np.float32)]}

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))

    def version(self):
        return 1


def _jpeg_bytes():
    import cv2
    ok, buf = cv2.imencode(".jpg", np.full((48, 48, 3), 120, np.uint8))
    assert ok
    return buf.tobytes()


def _frame():
    crop = np.full((48, 48, 3), 120, np.uint8)
    kps = np.asarray([[12, 12], [36, 12], [24, 24], [16, 36], [32, 36]],
                     dtype=np.float32)
    return (crop, kps, 1000.0)


def _worker(tmp_path, monkeypatch, *, det_bbox=(6, 6, 42, 42)):
    import motor.core.quality as quality
    monkeypatch.setattr(quality, "face_sharpness", lambda *a, **k: 100.0)
    cfg = _cfg()
    cfg.recovery_spool_root = str(tmp_path)
    cfg.recovery_scheduler_max_executions = 50
    w = object.__new__(InferenceWorker)
    w.cfg = cfg
    w.generation = "g1"
    w.resource_governor = None
    w._recovery_scheduler = None
    jpeg = _jpeg_bytes()
    w._encode_bytes = lambda img, *a, **k: jpeg
    w.identity = AutonomousIdentityService(
        _Store(), cfg, clock=lambda: 1000.0)
    emb = np.asarray([1, 0, 0, 0], dtype=np.float32)
    w._detect = lambda img, cam, roi=None, zones=True: [SimpleNamespace(
        bbox=det_bbox, det_score=0.95, embedding=emb, emb_norm=1.0)]
    w._publish_best_photo_update = lambda sk: None
    w._verify_evidence_readback = lambda ctx: None
    w._apply_decision = InferenceWorker._apply_decision.__get__(
        w, InferenceWorker)
    return w


def _use_short_lease(w):
    spool = w._recovery_scheduler.spool
    w._recovery_scheduler = RecoveryScheduler(
        spool, lease_s=0.01, max_executions_per_window=50,
        permission_fn=lambda _ctx: True)
    return spool


def test_persist_no_fabrica_tiempo_de_captura_demostrado(tmp_path, monkeypatch):
    w = _worker(tmp_path, monkeypatch)
    res = w._persist_recovery_durable(
        SimpleNamespace(reason="accumulating:1"),
        SimpleNamespace(ts=1000.0), "1:24:t", [_frame()],
        event_id="evt", camera_id="24", local_id=1)
    assert res is not None
    spool = w._recovery_scheduler.spool
    dirs = spool._iter_state_dirs("pending")
    assert len(dirs) == 1
    manifest = json.loads((dirs[0] / "manifest.json").read_text())
    member = manifest["members"][0]
    assert member["timing"]["time_domain"] != "source_clock"
    assert member["timing"]["alignment_method"] != "source_clock"
    assert member["original_id"].startswith("sha256:")
    assert member["geometry"]["bbox"] is not None


def test_pump_con_tiempo_solo_de_recepcion_no_identifica(tmp_path, monkeypatch):
    w = _worker(tmp_path, monkeypatch)
    w._persist_recovery_durable(
        SimpleNamespace(reason="accumulating:1"),
        SimpleNamespace(ts=1000.0), "1:24:t", [_frame()],
        event_id="evt", camera_id="24", local_id=1)
    _use_short_lease(w)
    w._recovery_durable_pump()
    st = w._recovery_scheduler.spool.stats()
    assert st.dead_letter == 1
    assert st.applied == 0


def _write_demonstrated_bundle(root, *, geometry_bbox=(0.125, 0.125, 0.875, 0.875)):
    spool = RecoverySpool(root)
    prov = RecoveryProvenance(
        instance="local:1", local_id=1, camera_id="24",
        origin_generation="g1", track_id="1:24:t", event_id="evt",
        request_id="req-1")
    bid = build_bundle_id(prov.origin_key, "req-1", 0, 1)
    oid = "sha256:" + hashlib.sha256(_jpeg_bytes()).hexdigest()
    mid = build_member_id(bid, oid)
    jpeg = _jpeg_bytes()
    timing = RecoveryTiming(
        pts=100.0, time_base=0.001, source_ts=1000.0,
        reception_wall_ts=1000.0, time_domain="pts",
        alignment_method="pts_direct", uncertainty_s=0.01)
    member = RecoveryMember(
        member_id=mid, original_id=oid, provenance=prov,
        sha256=hashlib.sha256(jpeg).hexdigest(), jpeg_ref="m0.jpg",
        timing=timing,
        geometry=RecoveryGeometry(
            width=48, height=48, bbox=geometry_bbox,
            bbox_space="normalized"),
        quality=1.0, sequence=1)
    bundle = RecoveryBundle(
        schema_version=1, bundle_id=bid, provenance=prov,
        reason="accumulating:1", members=(member,), created_at=1000.0)
    spool.write_bundle(bundle, {mid: jpeg})
    return bid, spool


def test_pump_aplica_una_vez_y_cierra(tmp_path, monkeypatch):
    w = _worker(tmp_path, monkeypatch)
    bid, spool = _write_demonstrated_bundle(tmp_path)
    w._recovery_scheduler = RecoveryScheduler(
        spool, lease_s=0.01, max_executions_per_window=50,
        permission_fn=lambda _ctx: True)
    calls = []
    seq = iter(["applied"])
    w._apply_decision_locked = lambda d, ctx: (
        calls.append(dict(ctx)) or next(seq))
    InferenceWorker._apply_decision.__get__(w, InferenceWorker)
    w._recovery_durable_pump()
    assert len(calls) == 1
    assert calls[0]["hq_idem_key"] == bid
    assert spool.stats().applied == 1


def test_reintento_tras_fallo_del_escritor_vuelve_a_aplicar(tmp_path, monkeypatch):
    w = _worker(tmp_path, monkeypatch)
    bid, spool = _write_demonstrated_bundle(tmp_path)
    w._recovery_scheduler = RecoveryScheduler(
        spool, lease_s=0.01, max_executions_per_window=50,
        permission_fn=lambda _ctx: True)
    calls = []
    seq = iter(["error", "applied"])
    w._apply_decision_locked = lambda d, ctx: (
        calls.append(dict(ctx)) or next(seq))
    InferenceWorker._apply_decision.__get__(w, InferenceWorker)
    w._recovery_durable_pump()
    assert len(calls) == 1
    assert spool.stats().applied == 0
    # Al fallar el escritor, la clave queda liberada (no bloquea el reintento).
    assert w.identity._hq_confirm_seen.get(bid) != "pending"
    time.sleep(0.05)
    w._recovery_durable_pump()
    assert len(calls) == 2
    assert calls[1]["hq_idem_key"] == bid
    assert spool.stats().applied == 1


def test_pump_rechaza_cara_no_asociada_a_la_geometria(tmp_path, monkeypatch):
    w = _worker(tmp_path, monkeypatch, det_bbox=(400, 400, 460, 460))
    bid, spool = _write_demonstrated_bundle(tmp_path)
    w._recovery_scheduler = RecoveryScheduler(
        spool, lease_s=0.01, max_executions_per_window=50,
        permission_fn=lambda _ctx: True)
    w._apply_decision_locked = lambda d, ctx: "applied"
    InferenceWorker._apply_decision.__get__(w, InferenceWorker)
    w._recovery_durable_pump()
    assert spool.stats().dead_letter == 1
    assert spool.stats().applied == 0
