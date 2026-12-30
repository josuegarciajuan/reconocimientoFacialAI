"""V4.12 — cupo de peticiones HQ: la cola no crece sin límite y entra lo nuevo."""
import time

from motor.core.compressed_ring_buffer import CodecParams, CompressedPacket
from motor.core.hq_history import HistoryConfig, MainHistoryService, PassRequest


class _Tap:
    def start(self):
        pass

    def stop(self):
        pass


def _svc(max_pending=4):
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        require_geometry=False, post_wait_max_s=0.0,
                        max_pending=max_pending)
    svc = MainHistoryService(
        on_candidate=lambda *a: None, decoder=lambda *a, **k: [],
        analyzer=lambda img: [], cfg=cfg, start_worker=False,
        tap_factory=lambda *a, **k: _Tap())
    svc.start([{"camera_id": str(50 + i), "local_id": 1,
                "url": f"rtsp://h/stream?channel={i+1}&subtype=1"}
               for i in range(8)])
    now = time.time()
    for i in range(8):
        ring = svc.buffers[str(50 + i)]
        ring.configurar_codec(CodecParams("h264", 64, 48, b""))
        ring.append(CompressedPacket(0, now - 8.0, b"x" * 32, keyframe=True))
        ring.append(CompressedPacket(0, now - 2.0, b"x" * 32, keyframe=False))
    return svc


def _req(i, t=None):
    t = time.time() - 4.0 if t is None else t
    return PassRequest(
        request_id=f"r{i}", local_id=1, camera_id=str(50 + i), event_id=f"e{i}",
        track_id=f"t{i}", session_key=f"1:{50+i}:t{i}", first_ts=t, last_ts=t,
        samples=(), frame_idx=i, frame_sha256=f"sha{i}", frame_bytes=10,
        ref_size=(64, 48), roi_norm=(0.2, 0.2, 0.6, 0.6),
    )


def test_cupo_descarta_la_mas_vieja_y_admite_la_nueva():
    svc = _svc(max_pending=4)
    for i in range(4):
        r = svc.submit(_req(i, t=time.time() - 4.0 + i * 0.05))
        assert r["admitted"] is True, r
    assert len(svc._enqueued) == 4
    r = svc.submit(_req(6, t=time.time() - 3.0))
    assert r["admitted"] is True and r["status"] == "queued"
    assert len(svc._enqueued) == 4
    assert svc.counters["hq_backlog_evicted"] == 1
    # la más vieja salió y la nueva entró
    assert "r6" in svc._enqueued and "r0" not in svc._enqueued
    assert "r0" in svc._terminal_requests


def test_peticion_descartada_no_se_decodifica():
    svc = _svc(max_pending=4)
    svc._terminal_requests.add("rx")
    svc._resolver_uno("rx", lambda img: [])   # no revienta ni decodifica
    assert svc._terminal_requests == {"rx"}


def test_una_peticion_viva_por_camara():
    from motor.core.hq_history import PassRequest
    svc = _svc()
    now = time.time()
    r1 = svc.submit(_req(0, t=now - 4.0))
    assert r1["admitted"] is True, r1
    # Segunda petición de la MISMA cámara (otra pista): se rechaza mientras la
    # primera siga viva.
    q = PassRequest(
        request_id="otra", local_id=1, camera_id="50", event_id="e9",
        track_id="t9", session_key="1:50:t9", first_ts=now - 4.0,
        last_ts=now - 3.5, samples=(), frame_idx=2, frame_sha256="y",
        frame_bytes=10, ref_size=(64, 48), roi_norm=(0.3, 0.3, 0.5, 0.5))
    r2 = svc.submit(q)
    assert r2["admitted"] is False and r2["status"] == "rejected_cam_busy"
    assert svc.counters["hq_rejected_cam_busy"] == 1
    # Cuando la primera termina, cabe otra.
    svc._terminal_requests.add(r1["request_id"])
    r3 = svc.submit(q)
    assert r3["admitted"] is True, r3
