"""V4.12 — rechazo temprano de ventanas irrecuperables (sin gastar decode)."""
import time

from motor.core.compressed_ring_buffer import CodecParams, CompressedPacket
from motor.core.hq_history import HistoryConfig, MainHistoryService, PassRequest


class _Tap:
    def start(self):
        pass

    def stop(self):
        pass


def _svc():
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        require_geometry=False, post_wait_max_s=0.0)
    svc = MainHistoryService(
        on_candidate=lambda *a: None, decoder=lambda *a, **k: [],
        analyzer=lambda img: [], cfg=cfg, start_worker=False,
        tap_factory=lambda *a, **k: _Tap())
    svc.start([{"camera_id": "50", "local_id": 1,
                "url": "rtsp://h/stream?channel=1&subtype=1"}])
    return svc


def _req(rid, first, last):
    return PassRequest(
        request_id=rid, local_id=1, camera_id="50", event_id="e",
        track_id="t", session_key=f"1:50:{rid}", first_ts=first,
        last_ts=last, samples=(), frame_idx=1, frame_sha256="x",
        frame_bytes=10, ref_size=(64, 48), roi_norm=(0.2, 0.2, 0.6, 0.6))


def test_sin_keyframe_previo_se_rechaza_al_admitir():
    svc = _svc()
    ring = svc.buffers["50"]
    ring.configurar_codec(CodecParams("h264", 64, 48, b""))
    now = time.time()
    # El keyframe retenido está fuera del margen de la ventana: ni la ventana
    # estricta ni la parcial pueden servirla (V4.12: la parcial se consulta
    # antes de rechazar).
    ring.append(CompressedPacket(0, now - 3.0, b"x" * 32, keyframe=True))
    # Simula el búfer en el momento en que la ventana ya no tiene keyframe
    # anterior (p. ej. la clave se expulsó mientras la petición esperaba).
    orig = ring.snapshot_decodificable_detalle
    ring.snapshot_decodificable_detalle = lambda *a, **k: {
        "ok": False, "motivo": "sin_keyframe_previo"}
    try:
        r = svc.submit(_req("old", now - 0.9, now - 0.8))
    finally:
        ring.snapshot_decodificable_detalle = orig
    assert r["admitted"] is False
    assert r["status"].startswith("rejected_")
    assert svc.counters["hq_rejected_sin_ventana"] == 1
    assert "old" not in svc._enqueued


def test_ventana_valida_se_admite_sin_cambios():
    svc = _svc()
    ring = svc.buffers["50"]
    ring.configurar_codec(CodecParams("h264", 64, 48, b""))
    now = time.time()
    ring.append(CompressedPacket(0, now - 8.0, b"x" * 32, keyframe=True))
    ring.append(CompressedPacket(0, now - 2.0, b"x" * 32, keyframe=False))
    r = svc.submit(_req("ok", now - 4.0, now - 3.0))
    assert r["admitted"] is True, r


def test_ventana_caducada_no_se_decodifica():
    import time
    svc = _svc()
    svc.cfg = type(svc.cfg)(**{**svc.cfg.__dict__, "max_age_s": 5.0}) \
        if hasattr(svc.cfg, "__dict__") else svc.cfg
    try:
        svc.cfg.max_age_s = 5.0
    except Exception:
        pass
    ring = svc.buffers["50"]
    ring.configurar_codec(CodecParams("h264", 64, 48, b""))
    now = time.time()
    ring.append(CompressedPacket(0, now - 30.0, b"x" * 32, keyframe=True))
    ring.append(CompressedPacket(0, now - 20.0, b"x" * 32, keyframe=False))
    req = _req("vieja", now - 22.0, now - 20.0)
    svc._requests[req.request_id] = req
    svc._enqueued.add(req.request_id)
    svc._resolver_uno(req.request_id, lambda img: [])
    assert svc.counters["hq_windows_too_old"] == 1
    assert svc.window_missing["window_too_old"] == 1


def test_con_ventana_parcial_no_se_rechaza_al_admitir():
    """V4.12: si hay keyframe posterior dentro del pase (ventana parcial) la
    peticion se ADMITE; el resolutor la entrega con cobertura parcial."""
    svc = _svc()
    ring = svc.buffers["50"]
    ring.configurar_codec(CodecParams("h264", 64, 48, b""))
    now = time.time()
    # Keyframe dentro del propio pase (posterior al inicio de la ventana).
    ring.append(CompressedPacket(0, now - 3.2, b"x" * 32, keyframe=False))
    ring.append(CompressedPacket(0, now - 2.5, b"x" * 32, keyframe=True))
    orig = ring.snapshot_decodificable_detalle
    ring.snapshot_decodificable_detalle = lambda *a, **k: {
        "ok": False, "motivo": "sin_keyframe_previo"}
    try:
        r = svc.submit(_req("parcial", now - 3.0, now - 2.0))
    finally:
        ring.snapshot_decodificable_detalle = orig
    assert r["admitted"] is True, r
    assert svc.counters.get("hq_rejected_sin_ventana", 0) == 0
    assert "parcial" in svc._enqueued
