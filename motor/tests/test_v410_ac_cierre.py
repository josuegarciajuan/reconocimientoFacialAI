#!/usr/bin/env python3
"""RF V4.10 — AC05 (geometría), AC06 (asociación temporal), AC03 (reintento
waiting_tail) y AC09 (clave idempotente estable)."""
import dataclasses
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.hq_history import (
    GeometryStore,
    HistoryConfig,
    MainHistoryService,
    PassRequest,
    TrackSample,
    asociar_cara,
    calibrar_geometria,
    interpolar_roi,
    puntuar_frame,
)


# ---------------------------------------------------------------------------
# AC06 — asociación temporal por trayectoria (TrackSample), extrapolación
# acotada y rechazo de intercambio entre personas simultáneas.
# ---------------------------------------------------------------------------

def _req(*, samples=(), roi_norm=(0.1, 0.1, 0.2, 0.2), ref=(100, 100)):
    return PassRequest(
        request_id="r", local_id=1, camera_id="1", event_id="e",
        session_key="1:1:7", track_id="7", first_ts=100.0, last_ts=110.0,
        frame_idx=1, frame_sha256="h", frame_bytes=10, ref_size=ref,
        roi_norm=roi_norm, samples=tuple(samples))


def test_interpolar_roi_entre_muestras():
    s = [TrackSample(100.0, (0.1, 0.1, 0.2, 0.2), 0.9, 1),
         TrackSample(110.0, (0.5, 0.1, 0.6, 0.2), 0.9, 2)]
    r = interpolar_roi(s, 105.0)
    assert r == pytest.approx((0.3, 0.1, 0.4, 0.2), abs=1e-6)


def test_interpolar_roi_extrapolacion_acotada():
    s = [TrackSample(100.0, (0.1, 0.1, 0.2, 0.2), 0.9, 1),
         TrackSample(110.0, (0.5, 0.1, 0.6, 0.2), 0.9, 2)]
    # Dentro del límite desde el final -> última muestra.
    assert interpolar_roi(s, 111.0, max_extrap_s=2.0) == pytest.approx(
        (0.5, 0.1, 0.6, 0.2))
    # Más allá -> None (sin cobertura temporal).
    assert interpolar_roi(s, 113.0, max_extrap_s=2.0) is None
    assert interpolar_roi(s, 97.0, max_extrap_s=2.0) is None


def test_asociar_cara_usa_trayectoria_en_t_no_ultima_muestra():
    samples = (TrackSample(100.0, (0.1, 0.1, 0.2, 0.2), 0.9, 1),
               TrackSample(110.0, (0.5, 0.1, 0.6, 0.2), 0.9, 2))
    req = _req(samples=samples, roi_norm=(0.1, 0.1, 0.2, 0.2))
    geom = calibrar_geometria((100, 100), (100, 100), source_profile="same_framing")
    # Cara en la posición interpolada a t=105 (0.3..0.4 -> px 30..40).
    faces = [{"bbox": [32, 12, 38, 18]}]
    # Con t=105: trayectoria -> unique.
    a_time = asociar_cara(req, faces, (100, 100), geom, t=105.0)
    assert a_time["state"] == "unique"
    assert a_time["track_interpolated"] is True
    # Sin t (ROI estática 0.1..0.2 -> px 10..20): la cara NO está -> none.
    a_static = asociar_cara(req, faces, (100, 100), geom)
    assert a_static["state"] == "none"


def test_asociar_cara_rechaza_sin_cobertura_temporal():
    samples = (TrackSample(100.0, (0.1, 0.1, 0.2, 0.2), 0.9, 1),)
    req = _req(samples=samples)
    geom = calibrar_geometria((100, 100), (100, 100), source_profile="same_framing")
    faces = [{"bbox": [12, 12, 18, 18]}]
    a = asociar_cara(req, faces, (100, 100), geom, t=110.0,
                     max_extrap_s=2.0)
    assert a["state"] == "unknown"
    assert a["reason"] == "track_sin_cobertura_temporal"


def test_asociacion_no_intercambia_personas_simultaneas():
    # Pista A (pase) a la izquierda; pista B (otra persona) a la derecha.
    samples_a = (TrackSample(100.0, (0.1, 0.1, 0.2, 0.2), 0.9, 1),
                 TrackSample(110.0, (0.1, 0.1, 0.2, 0.2), 0.9, 2))
    req_a = _req(samples=samples_a, roi_norm=(0.1, 0.1, 0.2, 0.2))
    geom = calibrar_geometria((100, 100), (100, 100), source_profile="same_framing")
    # Cara de B (derecha) en el instante del pase de A -> NO se asocia a A.
    faces_b = [{"bbox": [72, 12, 88, 28]}]
    a = asociar_cara(req_a, faces_b, (100, 100), geom, t=105.0)
    assert a["state"] == "none"


# ---------------------------------------------------------------------------
# AC05 — geometría: caché negativa con TTL + invalidación por reconexión
# ---------------------------------------------------------------------------

def test_geometria_cache_negativa_reintenta_tras_ttl():
    calls = {"n": 0}
    clock = {"t": 1000.0}

    def cal(sub, main, sub_jpeg=None, main_jpeg=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # primera calibración falla (caché negativa)
        return {"sx": 1.0, "sy": 1.0, "ox": 0.0, "oy": 0.0,
                "method": "scale", "validated": True, "error_px": 0.0,
                "inliers": 0, "key": "k"}

    g = GeometryStore(calibration_fn=cal, clock=lambda: clock["t"],
                      negative_ttl_s=10.0)
    assert g.get("c1", (100, 100), (100, 100)) is None
    assert calls["n"] == 1
    # Dentro del TTL: NO reintenta (sigue en caché negativa).
    clock["t"] = 1005.0
    assert g.get("c1", (100, 100), (100, 100)) is None
    assert calls["n"] == 1
    # TTL expirado: reintenta y calibra.
    clock["t"] = 1011.0
    r = g.get("c1", (100, 100), (100, 100))
    assert r is not None and calls["n"] == 2
    assert g.stats()["negative_retries"] >= 1


def test_reconnect_invalida_geometria():
    svc = MainHistoryService(start_worker=False,
                             cfg=HistoryConfig(enabled=True))
    svc.geometry.set("c1", (100, 100), (100, 100), {"sx": 1.0, "sy": 1.0,
                                                    "method": "scale"})
    antes = svc.geometry.stats()["invalidaciones"]
    svc.notify_reconnect("c1")
    despues = svc.geometry.stats()["invalidaciones"]
    assert despues == antes + 1


# ---------------------------------------------------------------------------
# AC03 — reintento de waiting_tail (no descartar el pase)
# ---------------------------------------------------------------------------

def _jpeg(img):
    import cv2
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def _img(w=64, h=48):
    a = np.zeros((h, w, 3), dtype=np.uint8)
    a[:, :] = 60
    a[10:40, 10:54] = 200
    return a


class _FakeRing:
    def __init__(self, jpg):
        self.jpg = jpg
        self.calls = 0

    def indice(self):
        return {"packets": 5, "first_ts": 985.0, "last_ts": 995.0,
                "span_s": 10.0, "bytes": 100, "entries": 5, "epoch": 1}

    def snapshot_decodificable_detalle(self, t0, t1, **kw):
        self.calls += 1
        # V4.12: `submit` consulta el búfer una vez (rechazo temprano de
        # ventanas sin keyframe), así que la primera consulta del RESOLUTOR es
        # la 2ª llamada. Se devuelve waiting_tail en las dos primeras para que
        # el resolutor siga ejercitando el reintento AC03.
        if self.calls < 3:
            return {"ok": False, "motivo": "waiting_tail"}
        return {
            "ok": True, "motivo": "", "codec": "mjpeg",
            "jpeg_frames": [{"jpeg": self.jpg, "capture_ts": 990.0,
                             "sequence": 1, "clock_uncertainty_s": 0.2,
                             "source_kind": "native_source_jpeg",
                             "source_epoch": 1}],
            "keyframe_seq": 1, "keyframe_ts": 990.0, "source_epoch": 1,
            "first_ts": 990.0, "last_ts": 990.0, "packet_count": 1,
            "max_gap_s": 0.0, "truncado": False,
        }


def test_waiting_tail_reintenta_y_entrega():
    img = _img()
    jpg = _jpeg(img)
    delivered = []
    face = {"bbox": [12, 12, 30, 30], "det_score": 0.9}
    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)  # reloj que AVANZA
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=1.0)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: delivered.append((req, hf)),
        decoder=lambda *a, **k: [], analyzer=lambda im: [face],
        clock=clk, cfg=cfg, start_worker=True,
        tap_factory=lambda url, cb, name="x": SimpleNamespace(
            start=lambda: None, stop=lambda: None))
    try:
        svc.start([{"camera_id": "1", "local_id": 1,
                    "url": "http://b:8111/c/1"}])
        ring = _FakeRing(jpg)
        svc.buffers["1"] = ring
        req = PassRequest(
            request_id="r-retry", local_id=1, camera_id="1", event_id="e1",
            session_key="1:1:7", track_id="7", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.8, 0.8), samples=())
        res = svc.submit(req)
        assert res["admitted"] is True
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert delivered, "no se reintentó waiting_tail"
        assert ring.calls >= 2
        assert int(svc.counters.get("hq_waiting_tail_retries", 0)) >= 1
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# AC12 — la cola drena y todas las solicitudes se resuelven (contabilidad)
# ---------------------------------------------------------------------------

class _OkRing(_FakeRing):
    def snapshot_decodificable_detalle(self, t0, t1, **kw):
        self.calls += 1
        ts = float(t0)
        return {
            "ok": True, "motivo": "", "codec": "mjpeg",
            "jpeg_frames": [{"jpeg": self.jpg, "capture_ts": ts,
                             "sequence": 1, "clock_uncertainty_s": 0.2,
                             "source_kind": "native_source_jpeg",
                             "source_epoch": 1}],
            "keyframe_seq": 1, "keyframe_ts": ts, "source_epoch": 1,
            "first_ts": ts, "last_ts": ts, "packet_count": 1,
            "max_gap_s": 0.0, "truncado": False,
        }


def test_cola_drena_todas_las_solicitudes():
    img = _img()
    jpg = _jpeg(img)
    delivered = []
    face = {"bbox": [12, 12, 30, 30], "det_score": 0.9}
    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=2, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=0.0, max_queue=16)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: delivered.append(req.request_id),
        decoder=lambda *a, **k: [], analyzer=lambda im: [face],
        clock=clk, cfg=cfg, start_worker=True,
        tap_factory=lambda url, cb, name="x": SimpleNamespace(
            start=lambda: None, stop=lambda: None))
    try:
        N = 6
        # V4.12: una sola petición viva por cámara. Para ejercitar el drenaje
        # de la COLA (AC12) se usa una cámara distinta por solicitud: con la
        # misma cámara, la 2ª sería rechazada como `rejected_cam_busy`.
        svc.start([{"camera_id": str(1 + i), "local_id": 1,
                    "url": f"http://b:8111/c/{1 + i}"} for i in range(N)])
        for i in range(N):
            svc.buffers[str(1 + i)] = _OkRing(jpg)
        for i in range(N):
            base = 990.0 + i * 10.0
            req = PassRequest(
                request_id=f"r{i}", local_id=1, camera_id=str(1 + i),
                event_id=f"e{i}", session_key=f"1:{1 + i}:{i}",
                track_id=str(i),
                first_ts=base, last_ts=base + 1.0, frame_idx=1,
                frame_sha256="h" * 64, frame_bytes=100, ref_size=(64, 48),
                roi_norm=(0.1, 0.1, 0.8, 0.8), samples=())
            assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 8.0
        while (len(delivered) < N or svc._queue.qsize() > 0) \
                and time.time() < deadline:
            time.sleep(0.02)
        assert len(delivered) == N, f"drenadas={len(delivered)}/{N}"
        assert svc._queue.qsize() == 0
        assert int(svc.counters.get("hq_pass_requests", 0)) == N
        assert int(svc.counters.get("hq_candidates_delivered", 0)) == N
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# AC01/AC02 (D03) — timestamps de RTSP con PTS REAL (no paso sintético 0.04)
# ---------------------------------------------------------------------------

def test_tap_rtsp_usa_pts_real_no_sintetico():
    from motor.core.hq_frame_provider import FFmpegPacketTap
    tap = FFmpegPacketTap("rtsp://127.0.0.1:1/x", lambda *a: None,
                          recv_clock=lambda: 500.0)
    vistos = []
    tap.on_packet = lambda pkt, codec, params: vistos.append(pkt.ts)
    sps = b"\x00\x00\x00\x01\x67\xf4\x00\x1e"
    items = [
        {"data": b"\x00\x00\x00\x01\x65\x88\x84\x21", "codec": "h264",
         "keyframe": True, "params": [sps], "pts": 10.0},
        {"data": b"\x00\x00\x00\x01\x41\x88\x84\x21", "codec": "h264",
         "keyframe": False, "params": [], "pts": 10.10},
    ]
    tap._procesar(None, items)
    assert len(vistos) == 2
    # Diferencia PTS real 0.10 s (NO el paso sintético de 0.04 s).
    assert abs((vistos[1] - vistos[0]) - 0.10) < 1e-6
    assert tap.stats["pts_reales"] == 2
    assert tap.stats["pts_sinteticos"] == 0


def test_tap_rtsp_sin_pts_se_marca_sintetico():
    from motor.core.hq_frame_provider import FFmpegPacketTap
    reloj = iter([500.0, 501.0])
    tap = FFmpegPacketTap("rtsp://127.0.0.1:1/x", lambda *a: None,
                          recv_clock=lambda: next(reloj))
    vistos = []
    t_pkt = []
    tap.on_packet = lambda pkt, codec, params: (vistos.append(pkt.ts),
                                                t_pkt.append(pkt))
    items = [{"data": b"\x00\x00\x00\x01\x65\x88\x84\x21", "codec": "h264",
              "keyframe": True, "params": [], "pts": None},
             {"data": b"\x00\x00\x00\x01\x41\x88\x84\x21", "codec": "h264",
              "keyframe": False, "params": [], "pts": None}]
    tap._procesar(None, items)
    assert tap.stats["pts_sinteticos"] == 2 and tap.stats["pts_reales"] == 0
    # La hora es la de recepción (1 s entre lecturas), no un paso fijo de 25 fps.
    assert abs((vistos[1] - vistos[0]) - 1.0) < 1e-6
    assert all(p.clock_domain == "receipt" and p.pts_synthetic for p in t_pkt)


# ---------------------------------------------------------------------------
# AC09 — clave idempotente ESTABLE (no depende de frame_idx de proceso)
# ---------------------------------------------------------------------------

def test_clave_idempotente_hq_history_estable_entre_frame_idx():
    """Dos entregas del mismo pase con distinto frame_idx (simula reinicio)
    deben colapsar en UNA sola aplicación: la clave no usa frame_idx."""

    def _key(event_id, session_key, request_id, frame_idx, source_kind):
        return (f"{event_id}:{session_key}:hqhist:{request_id}"
                if source_kind == "hq_history"
                else f"{event_id}:{frame_idx}:{session_key}")

    k1 = _key("e1", "1:1:7", "1:1:e1:1:1:7", 2_000_001, "hq_history")
    k2 = _key("e1", "1:1:7", "1:1:e1:1:1:7", 9_999_999, "hq_history")
    assert k1 == k2
    assert "2000001" not in k1 and "9999999" not in k2
    # La ruta live conserva la clave por frame_idx (comportamiento previo).
    kl = _key("e1", "1:1:7", "x", 5, "hq")
    assert kl == "e1:5:1:1:7"


# ---------------------------------------------------------------------------
# AC06/AC08 — integración en el servicio: 1:1 global y extensión reencolada
# ---------------------------------------------------------------------------

class _TsRing:
    """Ring de prueba que devuelve un frame en el inicio de la ventana."""

    def __init__(self, jpg):
        self.jpg = jpg

    def indice(self):
        return {"packets": 10, "first_ts": 0.0, "last_ts": 1e9,
                "span_s": 1e9, "bytes": 100, "entries": 10, "epoch": 1}

    def snapshot_decodificable_detalle(self, t0, t1, **kw):
        ts = float(t0)
        return {
            "ok": True, "motivo": "", "codec": "mjpeg",
            "jpeg_frames": [{"jpeg": self.jpg, "capture_ts": ts,
                             "sequence": 1, "clock_uncertainty_s": 0.2,
                             "source_kind": "native_source_jpeg",
                             "source_epoch": 1}],
            "keyframe_seq": 1, "keyframe_ts": ts, "source_epoch": 1,
            "first_ts": ts, "last_ts": ts, "packet_count": 1,
            "max_gap_s": 0.0, "truncado": False,
        }


def _service_for_assoc(delivered):
    img = _img()
    jpg = _jpeg(img)
    face = {"bbox": [20, 10, 40, 30], "det_score": 0.9}
    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=0.0, max_queue=16)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: delivered.append((req.request_id, hf)),
        decoder=lambda *a, **k: [], analyzer=lambda im: [face],
        clock=clk, cfg=cfg, start_worker=True)
    svc.start([{"camera_id": "1", "local_id": 1, "url": "http://b/c/1",
                "source_profile": "same_framing"}])
    svc.buffers["1"] = _TsRing(jpg)
    return svc


def test_dos_pistas_simultaneas_una_cara_no_se_confirman():
    """Dos pistas simultáneas de la misma cámara no confirman ambas.

    V4.12: la política es UNA petición viva por cámara, así que la primera
    entra y la segunda se rechaza en la admisión (`rejected_cam_busy`). Antes
    entraban las dos y la asociación global 1:1 marcaba ambigua la cara común.
    """
    delivered = []
    svc = _service_for_assoc(delivered)
    try:
        reqs = []
        for name in ("A", "B"):
            reqs.append(PassRequest(
                request_id=name, local_id=1, camera_id="1", event_id=name,
                session_key=f"1:1:{name}", track_id=name,
                first_ts=990.0, last_ts=991.0, frame_idx=1,
                frame_sha256="h" * 64, frame_bytes=100, ref_size=(64, 48),
                roi_norm=(0.1, 0.1, 0.7, 0.7), samples=()))
        assert svc.submit(reqs[0])["admitted"] is True
        segundo = svc.submit(reqs[1])
        assert segundo["admitted"] is False
        assert segundo["status"] == "rejected_cam_busy"
        deadline = time.time() + 5.0
        while time.time() < deadline and len(delivered) < 1:
            time.sleep(0.02)
        time.sleep(0.2)
        # Solo la pista admitida puede confirmarse.
        assert [d[0] for d in delivered] == ["A"]
        assert int(svc.counters.get("hq_rejected_cam_busy", 0)) >= 1
    finally:
        svc.stop()


def test_extension_se_reencola_y_procesa():
    delivered = []
    svc = _service_for_assoc(delivered)
    try:
        base = dict(
            request_id="ext1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:7", track_id="7", frame_idx=1,
            frame_sha256="h" * 64, frame_bytes=100, ref_size=(64, 48),
            roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        first = PassRequest(first_ts=990.0, last_ts=991.0, **base)
        assert svc.submit(first)["status"] == "queued"
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert len(delivered) == 1
        ext = PassRequest(first_ts=990.0, last_ts=996.0, **base)
        res = svc.submit(ext)
        assert res["admitted"] is True and res["status"] == "extended"
        deadline = time.time() + 5.0
        while len(delivered) < 2 and time.time() < deadline:
            time.sleep(0.02)
        assert len(delivered) == 2, "la extensión debe procesarse (revisión nueva)"
        assert int(svc.counters.get("hq_windows_extended", 0)) >= 1
        assert int(svc.counters.get("hq_windows_requeued", 0)) >= 1
    finally:
        svc.stop()


def test_ledger_ack_real_y_reenvio_idempotente(tmp_path):
    """AC08/AC09: DELIVERING -> ACK real -> reenvío tras 'reinicio' no duplica."""
    from motor.core.hq_request_ledger import HQRequestLedger
    delivered = []
    img = _img()
    jpg = _jpeg(img)
    face = {"bbox": [20, 10, 40, 30], "det_score": 0.9}
    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=0.0, max_queue=16)
    led_path = str(tmp_path / "hq_ledger.json")
    ledger = HQRequestLedger(led_path, clock=clk)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: delivered.append(req.request_id),
        decoder=lambda *a, **k: [], analyzer=lambda im: [face],
        clock=clk, cfg=cfg, start_worker=True, ledger=ledger)
    svc.start([{"camera_id": "1", "local_id": 1, "url": "http://b/c/1",
                "source_profile": "same_framing"}])
    svc.buffers["1"] = _TsRing(jpg)
    try:
        req = PassRequest(
            request_id="ack1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:7", track_id="7", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = svc.ledger.get("ack1")
            if st is not None and st.state == "DELIVERING":
                break
            time.sleep(0.02)
        assert svc.ledger.get("ack1").state == "DELIVERING"
        # Sin ACK todavía no está entregado/confirmado.
        assert svc.ledger.get("ack1").published is False
        res = svc.ack_request("ack1", ok=True, reason="worker_ok")
        assert res["status"] == "acked" and res["published"] is True
        assert int(svc.counters.get("hq_delivery_acked", 0)) == 1
        assert len(delivered) == 1

        # 'Reinicio': nueva instancia con el MISMO ledger en disco.
        svc.stop()
        ledger2 = HQRequestLedger(led_path, clock=clk)
        svc2 = MainHistoryService(
            on_candidate=lambda req, hf: delivered.append(req.request_id),
            decoder=lambda *a, **k: [], analyzer=lambda im: [face],
            clock=clk, cfg=cfg, start_worker=True, ledger=ledger2)
        svc2.start([{"camera_id": "1", "local_id": 1, "url": "http://b/c/1",
                     "source_profile": "same_framing"}])
        svc2.buffers["1"] = _TsRing(jpg)
        try:
            r2 = svc2.submit(req)
            assert r2["status"] == "deduplicated" and r2.get("terminal")
            time.sleep(0.2)
            assert len(delivered) == 1, "el pase ACKED no se re-entrega"
            dup = svc2.ack_request("ack1", ok=True, reason="repeticion")
            assert dup["status"] == "duplicate"
        finally:
            svc2.stop()
    finally:
        svc.stop()


def test_recibo_hq_correlacionado_exige_ingesta_final(tmp_path):
    """AC10/AC14: staging no acredita PHP/BD; final con foto_id sí."""
    from motor.stream_inference_worker import InferenceWorker
    w = InferenceWorker.__new__(InferenceWorker)
    w.generation = "gen1"
    w.clock = lambda: 100.0
    ctx = {"hq_confirmed": True, "hq_request_id": "r1",
           "camera_id": "1", "local_id": 1, "_foto_id": "corr1"}
    base = {"ok": True, "exists": True, "sidecar_ok": True,
            "correlation_id": "corr1", "sha256": "a" * 64,
            "location": "staging", "final_info": None}
    w._append_hq_e2e_receipt(ctx, base, str(tmp_path))
    r = w._hq_e2e_receipts[-1]
    assert r["readback_ok"] is True and r["php_ingested"] is False
    assert r["db_row"] is None
    final = {**base, "location": "final",
             "final_info": {"path": "admin/fotos_originales/9.jpg",
                            "foto_id": 9}}
    w._append_hq_e2e_receipt(ctx, final, str(tmp_path))
    r2 = w._hq_e2e_receipts[-1]
    assert r2["php_ingested"] is True and r2["db_row"] == 9
    assert r2["generation"] == "gen1" and r2["request_id"] == "r1"
    lines = (tmp_path / "motor" / "logs" / "hq_e2e_receipts.jsonl") \
        .read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


def test_planificador_justo_no_lo_bloquea_una_camara_ruidosa():
    """AC12: muchas peticiones de A no impiden atender B (round-robin)."""
    import threading
    img_a = _img()
    img_b = np.array(img_a, copy=True)
    img_b[:, :] = 0
    img_b[0:20, 0:20] = 250
    jpg_a, jpg_b = _jpeg(img_a), _jpeg(img_b)
    seen = []
    lock = threading.Lock()
    gate = threading.Event()

    def analyzer(im):
        color = "B" if float(np.asarray(im).max()) >= 200 else "A"
        # Mantener el resolutor ocupado mientras se acumula la cola de A y B.
        gate.wait(timeout=3.0)
        with lock:
            seen.append(color)
        return [{"bbox": [20, 10, 40, 30], "det_score": 0.9}]

    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=0.0, max_queue=64)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: None, decoder=lambda *a, **k: [],
        analyzer=analyzer, clock=clk, cfg=cfg, start_worker=False)
    svc.start([{"camera_id": "A", "local_id": 1, "url": "http://b/a",
                "source_profile": "same_framing"},
               {"camera_id": "B", "local_id": 1, "url": "http://b/b",
                "source_profile": "same_framing"}])
    svc.buffers["A"] = _TsRing(jpg_a)
    svc.buffers["B"] = _TsRing(jpg_b)
    # Pausamos el resolutor hasta tener la cola cargada (A*8 y luego B).
    svc._start_worker()
    # El resolutor puede consumir el primero; la cola ya demuestra la equidad:
    for i in range(8):
        svc.submit(PassRequest(
            request_id=f"A{i}", local_id=1, camera_id="A", event_id=f"a{i}",
            session_key=f"1:A:{i}", track_id=f"a{i}",
            first_ts=990.0 + i, last_ts=991.0 + i, frame_idx=1,
            frame_sha256="h" * 64, frame_bytes=100, ref_size=(64, 48),
            roi_norm=(0.1, 0.1, 0.7, 0.7), samples=()))
    svc.submit(PassRequest(
        request_id="B0", local_id=1, camera_id="B", event_id="b0",
        session_key="1:B:0", track_id="b0", first_ts=990.0, last_ts=991.0,
        frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
        ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=()))
    gate.set()
    try:
        deadline = time.time() + 5.0
        while "B" not in seen and time.time() < deadline:
            time.sleep(0.02)
        assert "B" in seen, f"B no se atendió (vistos={seen})"
        assert seen.index("B") <= 3, f"B quedó al final: {seen}"
        assert int(svc.counters.get("hq_fair_dispatches", 0)) >= 1
    finally:
        svc.stop()


def test_extension_fusiona_muestras_y_roi():
    delivered = []
    svc = _service_for_assoc(delivered)
    try:
        base = dict(
            request_id="ext2", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:8", track_id="8", frame_idx=1,
            frame_sha256="h" * 64, frame_bytes=100, ref_size=(64, 48),
            roi_norm=(0.10, 0.10, 0.30, 0.30),
            samples=(TrackSample(990.0, (0.10, 0.10, 0.30, 0.30), 0.9, 1),))
        first = PassRequest(first_ts=990.0, last_ts=991.0, **base)
        assert svc.submit(first)["status"] == "queued"
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        second = PassRequest(
            first_ts=990.0, last_ts=996.0,
            **{**base, "roi_norm": (0.40, 0.10, 0.60, 0.30),
               "samples": (TrackSample(996.0, (0.40, 0.10, 0.60, 0.30),
                                       0.9, 2),)})
        assert svc.submit(second)["status"] == "extended"
        merged = svc._requests["ext2"]
        assert len(merged.samples) == 2
        assert merged.roi_norm == (0.40, 0.10, 0.60, 0.30)
        assert merged.window_end >= 996.0
    finally:
        svc.stop()


class _AlwaysTailRing:
    def __init__(self, clock=None):
        self.calls = 0
        self._clock = clock or (lambda: 1000.0)

    def indice(self):
        # last_ts = reloj actual -> sin desfase de tail que amplíe el
        # presupuesto (la prueba evalua el agotamiento del presupuesto base).
        last = float(self._clock())
        return {"packets": 5, "first_ts": last - 10.0, "last_ts": last,
                "span_s": 10.0, "bytes": 100, "entries": 5, "epoch": 1}

    def snapshot_decodificable_detalle(self, t0, t1, **kw):
        self.calls += 1
        return {"ok": False, "motivo": "waiting_tail"}


def test_waiting_tail_agota_presupuesto_y_expira(tmp_path):
    from motor.core.hq_request_ledger import HQRequestLedger
    led = HQRequestLedger(str(tmp_path / "led.json"))
    t0 = time.time()
    clk = lambda: 1000.0 + (time.time() - t0)
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=False,
                        post_wait_max_s=0.0, tail_wait_max_s=0.25,
                        max_queue=16)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: None, decoder=lambda *a, **k: [],
        analyzer=lambda im: [], clock=clk, cfg=cfg, start_worker=True,
        ledger=led)
    svc.start([{"camera_id": "1", "local_id": 1, "url": "http://b/c/1"}])
    svc.buffers["1"] = _AlwaysTailRing(clk)
    try:
        req = PassRequest(
            request_id="tail1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:7", track_id="7", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = led.get("tail1")
            if st is not None and st.state == "EXPIRED":
                break
            time.sleep(0.05)
        assert led.get("tail1").state == "EXPIRED"
        assert int(svc.counters.get("hq_waiting_tail_retries", 0)) >= 1
    finally:
        svc.stop()


def test_rtsp_mismo_canal_declara_encuadre_para_geometria():
    svc = MainHistoryService(start_worker=False,
                             cfg=HistoryConfig(enabled=True))
    try:
        svc.start([{"camera_id": "c1", "local_id": 1,
                    "url": "rtsp://h/stream?channel=1&subtype=1"}])
        prof = svc._specs["c1"].get("source_profile")
        assert isinstance(prof, dict) and prof.get("same_framing") is True
        assert prof.get("basis", "").startswith("rtsp_mismo_canal")
    finally:
        svc.stop()


def test_broker_no_rechaza_historico_por_frescura():
    """AC07/AC14: un candidato hq_confirm antiguo NO es stale en el broker."""
    from motor.core.inference_broker import CandidateBroker as InferenceBroker, SubmitResult
    from motor.core.pipeline_contracts import FrameCandidate

    def _cand(src, cid):
        return FrameCandidate(
            candidate_id=cid, event_id="e1", local_id=1, camera_id="1",
            frame_idx=1, frame_ts=100.0, bucket_idx=0, priority=2,
            reasons=("hq", "hq_confirm") if src == "hq_confirm" else (),
            source=src)

    for pv2 in (False, True):
        b = InferenceBroker(max_frame_age_s=5.0, clock=lambda: 1000.0,
                            priority_v2=pv2)
        hist = _cand("hq_confirm", "hist-1")
        assert b.submit(hist) is SubmitResult.ACCEPTED
        live = _cand("stream", "live-1")
        assert b.submit(live) is SubmitResult.STALE


def test_ring_reserva_ventana_impide_eviccion_hasta_liberar():
    """AC03: ventana reservada no se evicta por antigüedad ni presupuesto."""
    from motor.core.compressed_ring_buffer import (CompressedPacket,
                                                   CompressedRingBuffer)
    rb = CompressedRingBuffer(window_s=5.0, max_window_s=5.0, pre_s=0.0,
                              post_s=0.0, budget_bytes=4000, auto_gop=False)
    for i in range(6):
        rb.append(CompressedPacket(
            seq=0, ts=100.0 + i, data=b"x" * 300,
            keyframe=(i % 2 == 0), codec="h264"))
    rb.reservar_ventana("r1", 100.0, 102.0, margen_s=0.5)
    assert rb.reservas_activas == 1
    # Más paquetes: la ventana reservada debe permanecer.
    for i in range(6, 16):
        rb.append(CompressedPacket(
            seq=0, ts=100.0 + i, data=b"x" * 300,
            keyframe=(i % 2 == 0), codec="h264"))
    primeros = [p.ts for p in rb.paquetes_entre(99.0, 103.0)]
    assert 100.0 in primeros, "la ventana reservada fue evictada"
    assert rb.reservas_evitadas >= 1
    assert rb.liberar_ventana("r1") is True
    assert rb.reservas_activas == 0
    # Tras liberar, nuevas entradas vuelven a evictar lo antiguo.
    for i in range(16, 30):
        rb.append(CompressedPacket(
            seq=0, ts=100.0 + i, data=b"x" * 300,
            keyframe=(i % 2 == 0), codec="h264"))
    assert rb.indice()["first_ts"] > 100.0


def test_servicio_reserva_y_libera_ventana():
    """AC03/AC08: el pase reserva su ventana y la libera al terminar."""
    events = []

    class _RingConReserva(_TsRing):
        def reservar_ventana(self, token, t0, t1, margen_s=0.0):
            events.append(("reserva", token))
            return {"ok": True}

        def liberar_ventana(self, token):
            events.append(("libera", token))
            return True

    delivered = []
    svc = _service_for_assoc(delivered)
    svc.buffers["1"] = _RingConReserva(svc.buffers["1"].jpg)
    try:
        req = PassRequest(
            request_id="resv1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:9", track_id="9", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = svc.ledger.get("resv1") if svc.ledger is not None else None
            if delivered and not svc._enqueued:
                break
            time.sleep(0.02)
        assert delivered, "el pase no se resolvio"
        assert ("reserva", "resv1") in events
        assert ("libera", "resv1") in events
        assert events.index(("reserva", "resv1")) < events.index(
            ("libera", "resv1"))
    finally:
        svc.stop()


def test_reconciliacion_recibo_staging_a_final(tmp_path):
    """AC10/AC14: un recibo en staging se eleva cuando PHP ya ingirio la foto."""
    import hashlib
    import json
    import cv2
    from motor.stream_inference_worker import InferenceWorker
    img = np.full((60, 80, 3), 120, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    jpg = buf.tobytes()
    sha = hashlib.sha256(jpg).hexdigest()
    final_dir = tmp_path / "admin" / "fotos_originales"
    final_dir.mkdir(parents=True)
    (final_dir / "77.jpg").write_bytes(jpg)
    sc = {"foto_id": "corrX", "identificador_unico": "corrX",
          "evidence_version": 1, "sha256": sha, "bytes": len(jpg),
          "width": 80, "height": 60,
          "dimensions": {"width": 80, "height": 60}, "foto_id_final": 77}
    (final_dir / "77.jpg.json").write_text(json.dumps(sc), encoding="utf-8")
    ev = tmp_path / "motor" / "photo_evidence"
    ev.mkdir(parents=True)
    (ev / "final_index.json").write_text(json.dumps({"entries": {
        "corrX": {"foto_id": 77,
                  "path": "admin/fotos_originales/77.jpg"}}}),
        encoding="utf-8")
    w = InferenceWorker.__new__(InferenceWorker)
    w.generation = "g1"
    w.clock = lambda: 100.0
    w._hq_e2e_receipts = [{
        "correlation_id": "corrX", "request_id": "r1", "generation": "g1",
        "local_id": 1, "camera_id": "2", "sha256": sha,
        "php_ingested": False, "db_row": None, "readback_ok": True,
        "location": "staging"}]
    n = w._reconcile_hq_receipts(str(tmp_path))
    assert n == 1
    rec = w._hq_e2e_receipts[0]
    assert rec["php_ingested"] is True and rec["db_row"] == 77
    assert rec["location"] == "final" and rec["readback_ok"] is True
    # El recibo final queda registrado en el JSONL de auditoria.
    lines = (tmp_path / "motor" / "logs" /
             "hq_e2e_receipts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


class _OldPtsRing:
    """Ring vivo por LLEGADA pero con PTS muy atrasado (caso RTSP real)."""

    def indice(self):
        return {"packets": 5, "first_ts": 0.0, "last_ts": 1.0,
                "span_s": 1.0, "bytes": 100, "entries": 5, "epoch": 1}

    def snapshot_decodificable_detalle(self, t0, t1, **kw):
        return {"ok": False, "motivo": "waiting_tail"}


def test_frescura_por_llegada_no_por_pts_y_salud_no_degradada():
    """AC01/AC03: main RTSP con PTS atrasado pero paquetes recientes no es stale."""
    clk = {"now": 1000.0}
    svc = MainHistoryService(start_worker=False, clock=lambda: clk["now"],
                             cfg=HistoryConfig(enabled=True, window_s=45.0,
                                               post_wait_max_s=0.0))
    try:
        svc.start([{"camera_id": "1", "local_id": 1,
                    "url": "rtsp://h/stream?channel=1&subtype=1"}])
        svc.buffers["1"] = _OldPtsRing()
        svc._cam("1")["ultimo_paquet_wall"] = 999.0  # llegada hace 1 s
        # Salud: no DEGRADED aunque el PTS (1.0) esté 999 s atrás.
        assert svc._salud_por_camara()["1"] in ("HISTORY_AVAILABLE", "HEALTHY")
        req = PassRequest(
            request_id="oldpts", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:7", track_id="7", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        res = svc.submit(req)
        assert res["admitted"] is True, res
        # Fuente realmente caída (sin llegadas): sigue rechazándose.
        svc._cam("1")["ultimo_paquet_wall"] = 500.0
        req2 = dataclasses.replace(req, request_id="oldpts2",
                                   session_key="1:1:8")
        res2 = svc.submit(req2)
        assert res2["status"] == "rejected_stale_source"
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# V4.11 — ventana parcial tolerante y trazabilidad por pase
# ---------------------------------------------------------------------------

def _ring_con_paquetes(tiempos, keyframes):
    from motor.core.compressed_ring_buffer import (CodecParams,
                                                   CompressedPacket,
                                                   CompressedRingBuffer)
    rb = CompressedRingBuffer(window_s=60.0, max_window_s=60.0, pre_s=0.0,
                              post_s=0.0, budget_bytes=10_000_000, auto_gop=False)
    rb.configurar_codec(CodecParams("h264", 640, 360, b"\x00\x00\x00\x01\x67"))
    for i, t in enumerate(tiempos):
        rb.append(CompressedPacket(
            seq=0, ts=float(t), data=b"x" * 50,
            keyframe=(t in keyframes), codec="h264"))
    return rb


def test_snapshot_parcial_usa_segmento_con_hueco_sin_ocultarlo():
    rb = _ring_con_paquetes(list(range(100, 106)) + list(range(115, 121)),
                            {100, 115})
    strict = rb.snapshot_decodificable_detalle(100.0, 120.0)
    assert strict["ok"] is False and strict["motivo"] in (
        "hueco_captura", "capture_gap")
    par = rb.snapshot_parcial_detalle(100.0, 120.0)
    assert par["ok"] is True
    assert par["cobertura"] == "parcial"
    assert par["motivo_original"] in ("hueco_captura", "capture_gap")
    assert par["packets"] and par["packets"][0].keyframe is True
    assert par["huecos"], "el hueco debe quedar registrado"


def test_snapshot_parcial_usa_keyframe_posterior_dentro_del_paso():
    rb = _ring_con_paquetes(list(range(105, 111)), {105})
    strict = rb.snapshot_decodificable_detalle(100.0, 110.0)
    assert strict["ok"] is False and strict["motivo"] == "sin_keyframe_previo"
    par = rb.snapshot_parcial_detalle(100.0, 110.0)
    assert par["ok"] is True and par["cobertura"] == "parcial"
    assert par["motivo_original"] == "sin_keyframe_previo"
    assert par["keyframe_ts"] == 105.0


def test_snapshot_parcial_sin_solape_falla_con_motivo():
    rb = _ring_con_paquetes(list(range(100, 106)), {100})
    par = rb.snapshot_parcial_detalle(200.0, 210.0)
    assert par["ok"] is False and par["motivo"] in (
        "waiting_tail", "head_evicted", "capture_gap")


def test_servicio_usa_ventana_parcial_y_lo_registra_en_evidencia():
    delivered = []

    class _RingParcial(_TsRing):
        def snapshot_decodificable_detalle(self, t0, t1, **kw):
            return {"ok": False, "motivo": "sin_keyframe_previo"}

        def snapshot_parcial_detalle(self, t0, t1, **kw):
            snap = _TsRing.snapshot_decodificable_detalle(self, t0, t1, **kw)
            snap.update({"cobertura": "parcial",
                         "motivo_original": "sin_keyframe_previo"})
            return snap

    svc = _service_for_assoc(delivered)
    svc.buffers["1"] = _RingParcial(svc.buffers["1"].jpg)
    try:
        req = PassRequest(
            request_id="parcial1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:9", track_id="9", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert delivered, "no se entregó con ventana parcial"
        rq, hf = delivered[0]
        assert hf.window_coverage == "parcial"
        assert hf.window_reason == "sin_keyframe_previo"
        assert int(svc.counters.get("hq_partial_windows", 0)) >= 1
        tr = {e["request_id"]: e for e in svc.pass_trace("1")}
        assert tr["parcial1"]["coverage"] == "parcial"
        assert tr["parcial1"]["outcome"] == "entregado"
    finally:
        svc.stop()


def test_trazabilidad_por_pase_registra_entrega_y_ack():
    delivered = []
    svc = _service_for_assoc(delivered)
    from motor.core.hq_request_ledger import HQRequestLedger
    svc.ledger = HQRequestLedger()
    try:
        req = PassRequest(
            request_id="trace1", local_id=1, camera_id="1", event_id="e",
            session_key="1:1:10", track_id="10", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(64, 48), roi_norm=(0.1, 0.1, 0.7, 0.7), samples=())
        assert svc.submit(req)["admitted"] is True
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert svc.ack_request("trace1", ok=True, reason="test")["status"] == "acked"
        row = svc.pass_trace("1")[-1]
        assert row["request_id"] == "trace1"
        assert row["outcome"] == "entregado_confirmado"
        assert row["candidate_delivered"] is True
        assert "ack" in row["stages"]
        # Rechazo terminal: queda trazado con motivo exacto.
        bad = dataclasses.replace(req, request_id="trace_bad",
                                  camera_id="X", session_key="1:X:11")
        res = svc.submit(bad)
        assert res["admitted"] is False
        rows = {e["request_id"]: e for e in svc.pass_trace()}
        assert rows["trace_bad"]["outcome"] == "rechazada"
        assert rows["trace_bad"]["motivo"] == "rejected_source_unavailable"
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# V4.11 — region nativa (caras pequenas) y seleccion multicriterio
# ---------------------------------------------------------------------------

def test_busqueda_en_recorte_nativo_de_region_detecta_cara_pequena():
    import cv2
    main = np.zeros((100, 200, 3), dtype=np.uint8)
    main[:, :] = 40
    main[40:80, 90:130] = 210
    svc = MainHistoryService(
        start_worker=False,
        cfg=HistoryConfig(enabled=True, require_geometry=True))
    svc._specs["1"] = {"source_profile": "same_framing",
                       "source_kind": "native_jpeg"}
    calls = {"full": 0, "crop": 0}

    def analyzer(im):
        if getattr(im, "shape", (0, 0))[1] >= 200:
            calls["full"] += 1
            return []          # la cara pequena no se ve en el frame completo
        calls["crop"] += 1
        return [{"bbox": [30, 30, 50, 60], "det_score": 0.9}]

    req = PassRequest(
        request_id="reg1", local_id=1, camera_id="1", event_id="e",
        session_key="1:1:7", track_id="7", first_ts=100.0, last_ts=101.0,
        frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
        ref_size=(100, 50), roi_norm=(0.40, 0.30, 0.70, 0.85), samples=(),
        window_start=99.0, window_end=103.0)
    try:
        hf = svc._elegir_mejor(req, [{"ts": 100.0, "frame": main}],
                               analyzer, "1")
        assert hf is not None, "la region nativa debio detectar la cara"
        assert calls["crop"] >= 1 and calls["full"] >= 1
        assert int(svc.counters.get("hq_region_crop_faces", 0)) >= 1
        assert hf.face_bbox[0] >= 80  # mapeada a coordenadas del main
    finally:
        svc.stop()


def test_puntuacion_penaliza_perfil_frente_a_frontal():
    import cv2
    img = np.zeros((80, 80, 3), dtype=np.uint8)
    img[20:60, 20:60] = 120
    bbox = (20, 20, 60, 60)
    front = puntuar_frame(img, bbox, det_score=0.9, yaw=0.0, pitch=0.0)
    side = puntuar_frame(img, bbox, det_score=0.9, yaw=70.0, pitch=0.0)
    assert front["score"] > side["score"]
    assert front["pose_factor"] > side["pose_factor"]


def test_consultar_pasos_filtra_por_camara_y_tiempo(tmp_path):
    from motor.audit.consultar_pasos import consultar
    p = tmp_path / "stream_status.json"
    p.write_text(json.dumps({"hq_history": {"pass_trace": [
        {"request_id": "a", "camera_id": "1", "received_at": 100.0,
         "outcome": "entregado", "coverage": "completa"},
        {"request_id": "b", "camera_id": "2", "received_at": 200.0,
         "outcome": "sin_candidato", "coverage": "parcial",
         "coverage_reason": "sin_keyframe_previo", "motivo": "sin_cara"},
    ]}}), encoding="utf-8")
    assert [r["request_id"] for r in consultar(str(p), camera="1")] == ["a"]
    assert [r["request_id"] for r in consultar(str(p), since=150.0)] == ["b"]
    assert consultar(str(p), camera="9") == []
