#!/usr/bin/env python3
"""RF V4.10 — D08 (procedencia sin inventar) y D05 (ACK antes de marcar entrega).

D08: V4.9 rellenaba keyframe_seq=0 / packet_seq=0 / codec="h264" cuando el
decoder no los aportaba, de modo que la compuerta de procedencia del worker
(`keyframe_seq is None -> unknown`) quedaba satisfecha con un valor inventado.
Aquí se exige: valor real si existe (0 es legítimo si procede), None si falta.

D05: el runner marcaba `request_id` en `_hq_history_seen` ANTES de saber si el
broker aceptaba el candidato; un rechazo perdía el pase. Ahora un rechazo no
marca `seen`, libera el pin y permite reintento.
"""
from types import SimpleNamespace

import numpy as np

from motor.core.hq_history import (
    HistoryConfig,
    HistoryFrame,
    MainHistoryService,
    PassRequest,
)


def _req():
    return PassRequest(
        request_id="r1", local_id=1, camera_id="15", event_id="e1",
        session_key="1:15:7", track_id="7", first_ts=99.0, last_ts=100.0,
        frame_idx=1, frame_sha256="h", frame_bytes=1, ref_size=(64, 48),
        roi_norm=(0.1, 0.1, 0.6, 0.6), samples=(),
        window_start=98.0, window_end=102.0)


def _img():
    return np.zeros((48, 64, 3), dtype=np.uint8)


def _analyzer(img):
    return [{"bbox": [10, 10, 40, 40], "det_score": 0.9}]


def _pick(frames):
    svc = MainHistoryService(start_worker=False,
                             cfg=HistoryConfig(enabled=True))
    # Capability declarada: la cámara de la prueba comparte encuadre sub/main.
    svc._specs["15"] = {"source_profile": "same_framing",
                        "source_kind": "native_jpeg"}
    return svc._elegir_mejor(_req(), frames, _analyzer, "15")


def test_provenance_absent_is_none_not_zero():
    hf = _pick([{"ts": 100.0, "frame": _img()}])
    assert hf is not None
    assert hf.keyframe_seq is None      # no inventa 0
    assert hf.packet_seq is None        # no inventa 0
    assert hf.clock_uncertainty_s is None  # no inventa 0
    assert hf.codec == ""               # no inventa "h264"


def test_provenance_zero_keyframe_is_legitimate():
    # Una secuencia que arranca en 0: 0 es un valor REAL, no "ausente".
    hf = _pick([{"ts": 100.0, "frame": _img(), "keyframe_seq": 0,
                 "incertidumbre_s": 0.05, "codec": "h264"}])
    assert hf is not None
    assert hf.keyframe_seq == 0
    assert hf.clock_uncertainty_s == 0.05
    assert hf.codec == "h264"


def test_provenance_real_keyframe_propagated():
    hf = _pick([{"ts": 100.0, "frame": _img(), "keyframe_seq": 17,
                 "incertidumbre_s": 0.2, "codec": "h265"}])
    assert hf is not None
    assert hf.keyframe_seq == 17
    assert hf.codec == "h265"


def test_historyframe_to_dict_preserves_none():
    hf = HistoryFrame(
        camera_id="15", local_id=1, capture_ts=1.0, capture_mono=1.0, pts=None,
        clock_uncertainty_s=None, jpeg=b"\xff\xd8\xff\xd9", width=4, height=4,
        packet_seq=None, keyframe_seq=None, codec="", source_size=(8, 8),
        association={})
    d = hf.to_dict()
    assert d["keyframe_seq"] is None
    assert d["packet_seq"] is None
    assert d["clock_uncertainty_s"] is None


# ---------------------------------------------------------------------------
# D05 — entrega: NO marcar el pase antes de que el broker acepte
# ---------------------------------------------------------------------------

class _Buf:
    def __init__(self):
        self.pinned = []
        self.unpinned = []

    def push(self, idx, ts, jpeg, **k):
        return True

    def pin(self, idx):
        self.pinned.append(idx)
        return True

    def unpin(self, idx):
        self.unpinned.append(idx)
        return True


class _Sup:
    def __init__(self, results):
        self.results = list(results)
        self.subs = []

    def submit(self, worker, cand):
        self.subs.append(cand)
        r = self.results.pop(0) if self.results else "accepted"
        return SimpleNamespace(value=r)


def _runner(sup):
    from motor.stream_runner import StreamRunner
    buf = _Buf()
    rt = SimpleNamespace(buffer=buf, worker=SimpleNamespace(),
                         spec=SimpleNamespace(local_id=1))
    r = StreamRunner.__new__(StreamRunner)
    r.supervisor = sup
    r.broker = SimpleNamespace(pending_by_camera=lambda: {})
    r.broker_v2 = False
    r._runtime_for = lambda cam: rt
    r._hq_history_seen = {}
    r._hq_history_seq = 0
    r._hq_history_counts = {"delivered": 0, "accepted": 0, "other": 0}
    return r, buf


def _hf():
    return HistoryFrame(
        camera_id="15", local_id=1, capture_ts=100.0, capture_mono=1.0,
        pts=None, clock_uncertainty_s=0.1, jpeg=b"\xff\xd8\xff\xd9",
        width=4, height=4, packet_seq=None, keyframe_seq=2, codec="h264",
        source_size=(8, 8), association={"state": "unique", "method": "scale"},
        request_id="r1", event_id="e1", session_key="1:15:7", track_id="7",
        window_start=99.0, window_end=103.0, crop_roi=(0.1, 0.1, 0.5, 0.5),
        crop_px=(1, 1, 5, 5), sha256="a" * 64, treatment="original")


def test_rejected_delivery_does_not_mark_seen_and_allows_retry():
    req = _req()
    sup = _Sup(["rejected", "accepted"])
    r, buf = _runner(sup)
    # 1er intento: el broker rechaza -> NO se marca el pase, se libera el pin.
    r._on_hq_history_resolved(req, _hf())
    assert "r1" not in r._hq_history_seen
    assert r._hq_history_counts["delivered"] == 0
    assert r._hq_history_counts["rejected"] == 1
    assert buf.unpinned  # pin liberado
    # 2º intento (mismo pase): el broker acepta -> recién ahora cuenta.
    r._on_hq_history_resolved(req, _hf())
    assert "r1" in r._hq_history_seen
    assert r._hq_history_counts["delivered"] == 1
    assert r._hq_history_counts["accepted"] == 1
    assert len(sup.subs) == 2
    # 3er aviso del mismo pase ya aceptado -> no duplica entrega.
    r._on_hq_history_resolved(req, _hf())
    assert len(sup.subs) == 2


def test_hq_confirm_conserva_evento_original_y_broker_acepta_cerrado():
    """AC07/AC14: el broker admite el histórico aunque su evento esté cerrado."""
    from motor.core.inference_broker import CandidateBroker, SubmitResult
    sup = _Sup([])
    r, _buf = _runner(sup)
    req = _req()
    b = CandidateBroker(max_frame_age_s=30.0, priority_v2=True)
    # El evento original ya está cerrado/terminal en el broker.
    b.close_event(str(req.event_id))
    r._on_hq_history_resolved(req, _hf())
    cand = sup.subs[0]
    # Se conserva el event_id original (coherencia de procedencia/sesión).
    assert cand.event_id == req.event_id
    assert cand.hq_context["event_id"] == req.event_id
    assert b.submit(cand) is SubmitResult.ACCEPTED
    assert b.stats()["dropped_stale"] == 0
