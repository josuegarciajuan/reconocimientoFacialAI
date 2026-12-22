"""RF V4.9 — pruebas de la captura HQ HISTÓRICA real y cierre del objetivo.

Se ejercitan componentes REALES (CompressedRingBuffer con lock +
snapshot_decodificable, MainHistoryService, geometría/asociación, worker,
runner, runtime_flags y auditoría de cobertura). Material sintético en
directorios temporales.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.compressed_ring_buffer import (CodecParams, CompressedPacket,
                                               CompressedRingBuffer)
from motor.core.config import Config
from motor.core.hq_history import (HistoryConfig, HistoryFrame, MainHistoryService,
                                   PassRequest, TrackSample, _recortar_nativo,
                                   asociar_cara, calibrar_geometria,
                                   map_roi_a_main, puntuar_frame)
from motor.core.pipeline_contracts import FrameCandidate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ring(window_s=45.0, budget_mb=128, codec="h264"):
    return CompressedRingBuffer(
        window_s=window_s, max_window_s=max(window_s, 60.0),
        pre_s=1.0, post_s=2.5, budget_bytes=budget_mb * 1024 * 1024,
        auto_gop=True, codec=codec,
        codec_params=CodecParams(codec, 64, 48, b""))


def _feed_ring(ring, *, t0, t1, step=0.5, gop=10.0, size=32):
    if getattr(ring, "codec_params", None) is None:
        ring.configurar_codec(CodecParams(ring.codec, 64, 48, b""))
    n = 0
    t = float(t0)
    while t <= float(t1) + 1e-9:
        kf = abs((t - t0) % gop) < 1e-9 or n == 0
        pkt = CompressedPacket(seq=0, ts=round(t, 3), data=b"x" * size,
                               keyframe=bool(kf), codec=ring.codec)
        ring.append(pkt)
        n += 1
        t += step
    return n


def _face(bbox=(30, 22, 50, 42), score=0.95, vec=(1, 0, 0, 0)):
    v = np.asarray(vec, dtype=np.float32)
    n = float(np.linalg.norm(v))
    v = v / n if n > 0 else v
    return SimpleNamespace(embedding=v, bbox=bbox, det_score=score, pose=None,
                           kps=None)


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(a))
    return a / n if n > 0 else a


class _FakeTap:
    def __init__(self, created):
        self.created = created
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        self.created.append(self)

    def stop(self):
        self.stopped = True


def _make_service(tmp_path, *, specs, decoder=None, analyzer=None,
                  clock=None, on_candidate=None, require_geometry=True):
    taps = []
    t = {"now": 1000.0}
    clk = clock or (lambda: t["now"])
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=require_geometry,
                        post_wait_max_s=0.0)
    delivered = []

    def _on_cand(req, hf):
        delivered.append((req, hf))
        if on_candidate is not None:
            on_candidate(req, hf)

    svc = MainHistoryService(
        on_candidate=_on_cand, decoder=decoder, analyzer=analyzer, clock=clk,
        cfg=cfg, start_worker=True,
        tap_factory=lambda url, on_packet, name="x": _FakeTap(taps))
    svc.start(specs)
    return svc, taps, t, delivered


def _main_img(h=96, w=128, fill=40):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :] = fill
    # textura para que Laplaciano no sea 0
    img[10:80:4, 10:110:4] = 200
    return img


# ===========================================================================
# A — BÚFER HISTÓRICO
# ===========================================================================

def test_A1_tap_continuo_todo_inventario_sin_lista_ni_max_taps():
    specs = [{"camera_id": f"cam{i}", "local_id": 1,
              "url": f"rtsp://h/stream?channel={i}&subtype=1"}
             for i in range(1, 7)]
    svc, taps, _t, _d = _make_service(
        None, specs=specs, decoder=lambda *a, **k: [])
    try:
        assert len(svc.taps) == 6
        assert len(taps) == 6 and all(t.started for t in taps)
        assert svc.cfg.window_s >= 30.0
        for cid in svc.buffers:
            st = svc.buffers[cid].stats()
            assert st["window_s"] >= 30.0
            assert st["auto_gop"] is True
    finally:
        svc.stop()


def test_A1c_buffer_adopta_codec_hevc_real():
    """Una cámara H.265 no debe rechazar todos los paquetes por codec_distinto:
    el búfer (creado h264) adopta el códec real mientras está vacío."""
    svc, _taps, _t, _d = _make_service(
        None, specs=[{"camera_id": "50", "local_id": 1,
                      "url": "rtsp://h/stream?channel=1&subtype=1"}],
        decoder=lambda *a, **k: [])
    try:
        ring = svc.buffers["50"]
        assert ring.codec == "h264"
        pkt = CompressedPacket(0, 100.0, b"x" * 32, keyframe=True, codec="h265")
        res = svc.on_packet("50", pkt, "h265",
                            CodecParams("h265", 64, 48, b""))
        assert res.get("ok") is True
        assert ring.codec == "h265"
        assert svc.por_camara["50"]["paquetes"] == 1
        # Tras haber paquetes no se cambia de códec (no se mezclan).
        assert ring.adoptar_codec("h264") is False
        assert ring.codec == "h265"
    finally:
        svc.stop()


def test_A1b_config_minimo_duro_30s(monkeypatch):
    monkeypatch.setenv("RF_HQ_HISTORY_WINDOW_S", "7")
    cfg = HistoryConfig.from_env(cameras=10)
    assert cfg.window_s >= 30.0
    assert cfg.max_window_s >= cfg.window_s


def test_A2_snapshot_decodificable_keyframe_y_gop():
    ring = _ring(window_s=45.0, budget_mb=256)
    _feed_ring(ring, t0=100.0, t1=130.0, step=1.0, gop=10.0)
    snap = ring.snapshot_decodificable(115.0, 118.0, margen_s=1.0)
    assert snap is not None
    # keyframe más reciente <= 115 es el de 110; paquetes hasta 118+1=119.
    assert snap["keyframe_ts"] == 110.0
    assert snap["packets"][0].seq == ring.keyframe_anterior(115.0).seq
    assert snap["first_ts"] == 110.0
    assert snap["last_ts"] == 119.0
    assert snap["packets"][0].keyframe is True
    # Sin keyframe anterior -> motivo exacto, None.
    assert ring.snapshot_decodificable(95.0, 98.0) is None
    det = ring.snapshot_decodificable_detalle(95.0, 98.0)
    assert det["ok"] is False and det["motivo"] == "sin_keyframe_previo"
    # Sin parametros de codec -> rechazo (no se decodifica a ciegas).
    ring2 = CompressedRingBuffer(window_s=45.0, budget_bytes=64 * 1024 * 1024)
    for i in range(20):
        ring2.append(CompressedPacket(0, 100.0 + i, b"x" * 32,
                                      keyframe=(i % 10 == 0)))
    assert ring2.snapshot_decodificable(105.0, 108.0) is None
    assert ring2.snapshot_decodificable_detalle(
        105.0, 108.0)["motivo"] == "sin_parametros_codec"


def test_A2b_ventana_evictada_y_hueco():
    # Ventana corta: 120 s de paquetes con ventana 20 s -> el inicio se pierde.
    ring = _ring(window_s=20.0, budget_mb=256)
    _feed_ring(ring, t0=100.0, t1=160.0, step=1.0, gop=5.0)
    det = ring.snapshot_decodificable_detalle(101.0, 104.0)
    assert det["ok"] is False
    assert det["motivo"] in ("sin_keyframe_previo", "ventana_evictada")
    # Hueco de captura incompatible entre paquetes de la ventana.
    ring3 = _ring(window_s=60.0, budget_mb=256)
    ring3.append(CompressedPacket(0, 100.0, b"a" * 16, keyframe=True))
    ring3.append(CompressedPacket(0, 101.0, b"b" * 16, keyframe=False))
    ring3.append(CompressedPacket(0, 120.0, b"c" * 16, keyframe=False))
    det3 = ring3.snapshot_decodificable_detalle(100.0, 119.5)
    assert det3["ok"] is False
    assert det3["motivo"] == "hueco_captura"


def test_A2c_lock_concurrente_append_y_snapshot():
    ring = _ring(window_s=45.0, budget_mb=128)
    ring.configurar_codec(CodecParams("h264", 64, 48, b""))
    errors = []
    stop = threading.Event()

    def writer():
        try:
            t = 100.0
            while not stop.is_set() and t < 160.0:
                ring.append(CompressedPacket(
                    0, t, b"x" * 64,
                    keyframe=(int(t) % 10 == 0 or t == 100.0)))
                t += 0.1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(200):
                ring.snapshot_decodificable(100.0, 160.0)
                ring.indice()
                ring.stats()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    th1 = threading.Thread(target=writer)
    th2 = threading.Thread(target=reader)
    th1.start()
    th2.start()
    th1.join(timeout=10)
    stop.set()
    th2.join(timeout=10)
    assert not errors
    assert ring.stats()["snapshots_ok"] + ring.stats()["snapshots_fail"] >= 0


def test_A3_pase_hace_20s_se_recupera_del_buffer_sin_rtsp_nueva():
    t = {"now": 1000.0}
    now = 1000.0
    pass_first, pass_last = now - 21.0, now - 20.0

    def _decoder(snap, t0, t1, timeout_s=20.0):
        assert snap["t0"] <= pass_first + 0.01
        assert snap["t1"] >= pass_last
        ts = (pass_first + pass_last) / 2.0
        return [{"ts": ts, "frame": _main_img(), "incertidumbre_s": 0.1,
                 "keyframe_seq": snap["keyframe_seq"],
                 "pts_presentacion": ts}]

    def _analyzer(img):
        return [_face()]  # bbox en main dentro de la ROI mapeada

    specs = [{"camera_id": "15", "local_id": 1,
              "url": "rtsp://h/stream?channel=1&subtype=1",
              "same_framing": True,
              "same_framing_basis": "mismo_canal_prueba"}]
    svc, taps, _t, delivered = _make_service(
        None, specs=specs, decoder=_decoder, analyzer=_analyzer,
        clock=lambda: t["now"])
    try:
        # Llenar el búfer como lo haría el tap continuo (sin abrir RTSP nueva).
        _feed_ring(svc.buffers["15"], t0=now - 50.0, t1=now, step=0.5, gop=5.0)
        req = PassRequest(
            request_id="1:15:e1:1:15:7", local_id=1, camera_id="15",
            event_id="e1", session_key="1:15:7", track_id="7",
            first_ts=pass_first, last_ts=pass_last, frame_idx=10,
            frame_sha256="h" * 64, frame_bytes=1234, ref_size=(64, 48),
            roi_norm=(0.2, 0.2, 0.4, 0.4), samples=(
                TrackSample(pass_first, (0.2, 0.2, 0.4, 0.4), 0.95, 10),))
        adm = svc.submit(req)
        assert adm["admitted"] is True and adm["status"] == "queued"
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert delivered, "no se recupero el pase desde el buffer historico"
        rq, hf = delivered[0]
        assert isinstance(hf, HistoryFrame)
        assert hf.request_id == req.request_id
        assert hf.association["state"] == "unique"
        assert hf.treatment == "original"
        assert hf.source_size == (128, 96)
        assert hf.sha256 and len(hf.jpeg) > 0
        assert hf.window_start <= pass_first and hf.window_end >= pass_last
        # Un solo tap creado (no se abrió una sesión RTSP por pase).
        assert len(taps) == 1
    finally:
        svc.stop()


def test_A4_motivos_exactos_sin_confirmacion_ficticia():
    # V4.10 (D02): HTTP MJPEG ya NO es "sin tap": tiene fuente histórica
    # nativa de JPEG (NativeJpegHistorySource) seleccionada por capacidades.
    specs = [{"camera_id": "httpcam", "local_id": 1,
              "url": "http://127.0.0.1:8111/camaraip/stream?camera=x"}]
    svc, taps, _t, delivered = _make_service(
        None, specs=specs, decoder=lambda *a, **k: [])
    try:
        assert len(taps) == 0  # no hay tap comprimido (correcto para MJPEG)
        assert svc.por_camara["httpcam"]["source_kind"] == "native_jpeg"
        assert svc.por_camara["httpcam"]["sin_tap"] is False
        assert "httpcam" in svc.jpeg_sources
        req = PassRequest(
            request_id="r-http", local_id=1, camera_id="httpcam",
            event_id="e", session_key="1:httpcam:1", track_id="1",
            first_ts=100.0, last_ts=101.0, frame_idx=1,
            frame_sha256="h", frame_bytes=10, ref_size=(64, 48),
            roi_norm=(0.1, 0.1, 0.3, 0.3), samples=())
        # Búfer JPEG vacío y pase antiguo (reloj 1000) -> sin histórico posible.
        res = svc.submit(req)
        assert res["admitted"] is False
        assert res["status"] == "rejected_without_history"
        deadline = time.time() + 1.0
        while time.time() < deadline and not svc.motives:
            time.sleep(0.02)
        assert not delivered
    finally:
        svc.stop()

    # Decoder con timeout -> motivo decode_timeout, sin candidato.
    def _timeout(snap, t0, t1, timeout_s=20.0):
        raise RuntimeError("ffmpeg_decode_timeout")

    t = {"now": 1000.0}
    specs2 = [{"camera_id": "15", "local_id": 1,
               "url": "rtsp://h/stream?channel=1&subtype=1"}]
    svc2, _taps, _t, delivered2 = _make_service(
        None, specs=specs2, decoder=_timeout, analyzer=lambda img: [],
        clock=lambda: t["now"])
    try:
        _feed_ring(svc2.buffers["15"], t0=950.0, t1=1000.0, step=0.5, gop=5.0)
        req = PassRequest(
            request_id="r-to", local_id=1, camera_id="15", event_id="e",
            session_key="1:15:1", track_id="1", first_ts=975.0,
            last_ts=976.0, frame_idx=1, frame_sha256="h", frame_bytes=10,
            ref_size=(64, 48), roi_norm=(0.2, 0.2, 0.4, 0.4), samples=())
        svc2.submit(req)
        deadline = time.time() + 3.0
        while time.time() < deadline and svc2.counters.get(
                "hq_decode_timeouts", 0) < 1:
            time.sleep(0.02)
        assert svc2.counters.get("hq_decode_timeouts", 0) == 1
        assert svc2.window_missing.get("decode_timeout", 0) == 1
        assert not delivered2
    finally:
        svc2.stop()


# ===========================================================================
# B — TIEMPO Y ASOCIACIÓN
# ===========================================================================

def test_B1_asociacion_unique_ambiguo_unknown():
    req = PassRequest(
        request_id="r", local_id=1, camera_id="15", event_id="e",
        session_key="1:15:7", track_id="7", first_ts=100.0, last_ts=101.0,
        frame_idx=1, frame_sha256="h", frame_bytes=10, ref_size=(64, 48),
        roi_norm=(0.2, 0.2, 0.4, 0.4), samples=())
    geom = calibrar_geometria((64, 48), (128, 96), source_profile="same_framing")
    assert geom is not None and geom["method"] == "scale"
    main = (128, 96)
    # Un face mapeado dentro de la ROI -> unique.
    a = asociar_cara(req, [{"bbox": [30, 22, 50, 42]}], main, geom)
    assert a["state"] == "unique" and a["face_index"] == 0
    # Dos faces dentro -> ambiguous (no se mezcla).
    a2 = asociar_cara(req, [{"bbox": [30, 22, 50, 42]},
                            {"bbox": [34, 24, 52, 44]}], main, geom)
    assert a2["state"] == "ambiguous"
    # Ninguna face -> none.
    a3 = asociar_cara(req, [{"bbox": [100, 70, 120, 90]}], main, geom)
    assert a3["state"] == "none"
    # Geometría ausente con require_geometry -> unknown (no se inventa ROI).
    a4 = asociar_cara(req, [{"bbox": [30, 22, 50, 42]}], main, None,
                      require_geometry=True)
    assert a4["state"] == "unknown"
    # Geometría ausente sin exigir: solo si UNA cara -> unique full_frame.
    a5 = asociar_cara(req, [{"bbox": [30, 22, 50, 42]}], main, None,
                      require_geometry=False)
    assert a5["state"] == "unique" and a5["method"] == "full_frame"
    a6 = asociar_cara(req, [{"bbox": [30, 22, 50, 42]},
                            {"bbox": [60, 40, 90, 70]}], main, None,
                      require_geometry=False)
    assert a6["state"] == "ambiguous"


def test_B2_geometria_distinta_resolucion_y_crop():
    # Escala distinta 704x576 -> 1408x1152 (mismo aspecto): ROI se duplica.
    g = calibrar_geometria((704, 576), (1408, 1152), source_profile="same_framing")
    mapped = map_roi_a_main((0.25, 0.5, 0.5, 0.75), g, (704, 576),
                            (1408, 1152))
    assert mapped == pytest.approx((0.25, 0.5, 0.5, 0.75), abs=1e-6)
    # Encajes con distinta relación de aspecto sin imágenes -> None (no se
    # asume encuadre por ser la misma cámara).
    assert calibrar_geometria((704, 576), (1920, 1080)) is None
    # Transformación con desplazamiento (crop) mapea correctamente.
    gc = {"sx": 2.0, "sy": 2.0, "ox": -10.0, "oy": -8.0, "method": "crop",
          "validated": True, "error_px": 0.5, "key": "k"}
    m = map_roi_a_main((0.0, 0.0, 0.5, 0.5), gc, (100, 100), (200, 200))
    assert m is not None
    assert m[0] == pytest.approx(max(0.0, -10.0 / 200.0))
    assert m[2] == pytest.approx((100 - 10) / 200.0)


def test_B3_worker_correspondencia_temporal_hq_history(tmp_path):
    from motor.stream_inference_worker import InferenceWorker
    cfg = Config()
    cfg.hq_history_clock_tol_s = 0.9
    w = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {}, stats=lambda: {}),
        supervisor=None, buffer_for=lambda *a: None, release=lambda *a: None,
        store=None, cfg=cfg, sink=None, identity=None,
        review_root=str(tmp_path), local_id=1, generation="g1")
    w.frame_resolver = lambda *a: {"ok": True, "sha256": "abc", "size": 100}
    cand = FrameCandidate(
        candidate_id="hqhist-15-1", event_id="e1", local_id=1,
        camera_id="15", frame_idx=2_000_001, frame_ts=105.0,
        bucket_idx=0, quality=0.0, motion_ratio=0.0, priority=2,
        source="hq_confirm")
    base = {
        "source_kind": "hq_history", "request_id": "1:15:e1:1:15:7",
        "event_id": "e1", "session_key": "1:15:7", "track_id": "7",
        "window_start": 100.0, "window_end": 110.0, "capture_ts": 105.0,
        "clock_uncertainty_s": 0.2,
        "association": {"state": "unique", "method": "scale"},
        "hq_active": True, "frame_id": "hqhist-15-1",
        "frame_sha256": "abc", "frame_bytes": 100, "keyframe_seq": 3,
    }
    st, _r = w._hq_temporal_state(cand, dict(base))
    assert st == "demonstrated"
    # Reloj incierto -> unknown.
    st2, _ = w._hq_temporal_state(
        cand, dict(base, clock_uncertainty_s=5.0))
    assert st2 == "unknown"
    # Fuera de ventana -> incompatible.
    st3, _ = w._hq_temporal_state(cand, dict(base, capture_ts=200.0))
    assert st3 == "incompatible"
    # Asociación ambigua -> incompatible.
    st4, _ = w._hq_temporal_state(
        cand, dict(base, association={"state": "ambiguous",
                                      "method": "scale"}))
    assert st4 == "incompatible"
    # Geometría desconocida -> unknown.
    st5, _ = w._hq_temporal_state(
        cand, dict(base, association={"state": "unique", "method": ""}))
    assert st5 == "unknown"
    # Huella incoherente -> incompatible.
    w.frame_resolver = lambda *a: {"ok": True, "sha256": "otro", "size": 100}
    st6, _ = w._hq_temporal_state(cand, dict(base))
    assert st6 == "incompatible"


# ===========================================================================
# C — CLASIFICACIÓN, EVIDENCIA Y CONTADORES
# ===========================================================================

class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32)
                      for k, v in encs.items()}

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


def test_C1_seleccion_vacia_no_cuenta_como_request(tmp_path):
    from motor.stream_inference_worker import InferenceWorker
    cfg = Config()
    cfg.stream_hq_enabled = False
    w = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {}, stats=lambda: {}),
        supervisor=None, buffer_for=lambda *a: None, release=lambda *a: None,
        store=None, cfg=cfg, sink=None, identity=None,
        review_root=str(tmp_path), local_id=1, generation="g1")
    ctx = {"source_kind": "hq_history", "hq_active": True}
    idx = w._select_hq_face([], ctx, np.zeros((20, 20, 3), np.uint8))
    assert idx is None
    assert int(getattr(w, "hq_select_miss", 0)) == 1
    assert int(getattr(w, "hq_assist_requests", 0)) == 0
    assert int(getattr(w, "hq_assist_rejected", 0)) == 0
    # Una sola cara en el recorte -> ok.
    idx2 = w._select_hq_face([_face()], ctx, np.zeros((20, 20, 3), np.uint8))
    assert idx2 == 0
    assert int(getattr(w, "hq_select_ok", 0)) == 1


def test_C2_original_nativo_sin_upscaling_y_score_real():
    img = _main_img(h=96, w=128)
    crop = _recortar_nativo(img, (30, 22, 50, 42), margen=0.35)
    assert crop is not None
    assert crop["width"] == crop["crop_px"][2] - crop["crop_px"][0]
    assert crop["height"] == crop["crop_px"][3] - crop["crop_px"][1]
    assert crop["width"] <= 128 and crop["height"] <= 96
    assert crop["jpeg"][:2] == b"\xff\xd8"
    s = puntuar_frame(img, (30, 22, 50, 42), det_score=0.9,
                      capture_ts=105.0, window_start=100.0, window_end=110.0)
    assert s["score"] > 0 and s["face_px"] == 20.0
    # Una cara más grande puntúa más (más píxeles reales) con misma nitidez.
    s2 = puntuar_frame(img, (20, 15, 70, 65), det_score=0.9, capture_ts=105.0,
                       window_start=100.0, window_end=110.0)
    assert s2["face_px"] > s["face_px"] and s2["score"] > 0


def test_C3_e2e_historico_confirma_y_persiste_en_ledger(tmp_path):
    """E2E aislado: pase -> MainHistoryService -> hq_confirm -> worker ->
    confirm_with_hq persistido; y rechazo sin mutación si falta la huella."""
    from motor.core.identity_service import (AutonomousIdentityService,
                                             _Session)
    import motor.stream_inference_worker as siw

    v = np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    store = _MiniStore({"P1": [v]})
    cfg_svc = Config()
    cfg_svc.stream_hq_enabled = False
    cfg_svc.pending_pool_cross_camera = False
    cfg_svc.stream_torso_enabled = False
    cfg_svc.best_photo_v3 = False
    cfg_svc.identity_min_sharpness = 0.0
    cfg_svc.identity_sharpness_normalize = False
    cfg_svc.hq_history_clock_tol_s = 0.9
    svc_id = AutonomousIdentityService(
        store, cfg_svc, clock=lambda: 100.0,
        hq_ledger_path=str(tmp_path / "ledger.json"))
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc_id._sessions["1:15:7"] = [s]

    now = 1000.0
    t = {"now": now}
    pass_first, pass_last = now - 21.0, now - 20.0

    def _decoder(snap, t0, t1, timeout_s=20.0):
        ts = (pass_first + pass_last) / 2.0
        return [{"ts": ts, "frame": _main_img(), "incertidumbre_s": 0.1,
                 "keyframe_seq": snap["keyframe_seq"], "pts_presentacion": ts}]

    def _analyzer(img):
        return [_face()]

    specs = [{"camera_id": "15", "local_id": 1,
              "url": "rtsp://h/stream?channel=1&subtype=1",
              "same_framing": True,
              "same_framing_basis": "mismo_canal_prueba"}]
    hsvc, _taps, _t, delivered = _make_service(
        None, specs=specs, decoder=_decoder, analyzer=_analyzer,
        clock=lambda: t["now"])
    try:
        _feed_ring(hsvc.buffers["15"], t0=now - 50.0, t1=now, step=0.5,
                   gop=5.0)
        req = PassRequest(
            request_id="1:15:e1:1:15:7", local_id=1, camera_id="15",
            event_id="e1", session_key="1:15:7", track_id="7",
            first_ts=pass_first, last_ts=pass_last, frame_idx=10,
            frame_sha256="h" * 64, frame_bytes=1234, ref_size=(64, 48),
            roi_norm=(0.2, 0.2, 0.4, 0.4), samples=(TrackSample(
                pass_first, (0.2, 0.2, 0.4, 0.4), 0.95, 10),))
        hsvc.submit(req)
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert delivered
        rq, hf = delivered[0]

        # Worker + runner-like hq_confirm (mismo contrato que el runner real).
        w = siw.InferenceWorker(
            broker=SimpleNamespace(pending=lambda: 0,
                                   pending_by_camera=lambda: {},
                                   stats=lambda: {}),
            supervisor=None, buffer_for=lambda *a: None,
            release=lambda *a: None, store=store, cfg=cfg_svc, sink=None,
            identity=svc_id, review_root=str(tmp_path), local_id=1,
            generation="g1")
        w.frame_resolver = lambda local, cam, fid, fidx: {
            "ok": True, "sha256": hf.sha256, "size": len(hf.jpeg),
            "ts": hf.capture_ts, "clock_domain": "captura"}
        cand = FrameCandidate(
            candidate_id="hqhist-15-1", event_id="e1", local_id=1,
            camera_id="15", frame_idx=2_000_001, frame_ts=hf.capture_ts,
            bucket_idx=0, quality=0.0, motion_ratio=0.0, priority=2,
            source="hq_confirm")
        hq_ctx = dict(hf.to_dict())
        hq_ctx.update({
            "source_kind": "hq_history", "hq_active": True,
            "frame_id": "hqhist-15-1", "frame_idx": 2_000_001,
            "frame_sha256": hf.sha256, "frame_bytes": len(hf.jpeg),
            "ts": hf.capture_ts, "event_id": "e1",
            "session_key": "1:15:7", "track_id": "7",
            "request_id": req.request_id,
        })
        img = _decode_jpeg(hf.jpeg)
        assert img is not None

        class _Sink:
            """Sink mínimo: registra la aplicación durable del escritor único."""
            def __init__(self):
                self.applied = []

            def is_applied(self, key):
                return any(a.get("key") == key for a in self.applied)

            def apply(self, payload):
                k = payload.get("key")
                if self.is_applied(k):
                    return "duplicate"
                self.applied.append(dict(payload))
                return "applied"

            def stats(self):
                return {"applied": len(self.applied)}

        sink = _Sink()
        w.sink = sink
        w._handle(cand, img, _face(bbox=(5, 5, 25, 25)), 0,
                  hq_confirm=dict(hq_ctx))
        assert int(w.hq_assist_requests) == 1
        assert int(getattr(w, "hq_assist_temporal_rejected", 0)) == 0
        assert svc_id.hq_confirm_temporal_rejected == 0
        # V4.10 (D14): aserciones REALES (antes eran tautológicas:
        # `confirmed >= 1 or rejected >= 0` y `ledger.exists() or confirmed >= 0`,
        # siempre verdaderas). Con un sink de escritor único que aplica de verdad,
        # el recorrido completo pase -> hq_confirm -> confirm_with_hq ->
        # _apply_decision -> release(applied=True) -> ledger "applied" debe
        # confirmar EXACTAMENTE una vez y persistir la clave durable.
        assert int(w.hq_assist_requests) == 1
        assert svc_id.hq_confirm_confirmed == 1
        assert svc_id.hq_confirm_rejected == 0
        assert len(sink.applied) == 1
        ledger = tmp_path / "ledger.json"
        assert ledger.exists()
        _led = json.loads(ledger.read_text())
        # V4.10 (AC09): clave estable del pase (no frame_idx de proceso).
        _stable = "e1:1:15:7:hqhist:1:15:e1:1:15:7"
        assert _stable in _led.get("applied", {}), _led
        assert _stable not in _led.get("pending", {}), _led

        # Rechazo sin mutación cuando la huella no coincide.
        w.frame_resolver = lambda *a: {
            "ok": True, "sha256": "distinto", "size": len(hf.jpeg)}
        antes = svc_id.hq_confirm_confirmed
        w._handle(cand, img, _face(bbox=(5, 5, 25, 25)), 0,
                  hq_confirm=dict(hq_ctx))
        assert svc_id.hq_confirm_confirmed == antes
        assert int(w.hq_assist_temporal_rejected) >= 1
    finally:
        hsvc.stop()


def _decode_jpeg(jpeg):
    import cv2
    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)


def test_C4_runner_entrega_hq_history_un_candidato_por_pase():
    from motor.stream_runner import StreamRunner

    pushed = []

    class _Buf:
        def push(self, idx, ts, jpeg, **k):
            pushed.append(idx)

        def pin(self, idx):
            return True

        def unpin(self, idx):
            return True

    class _Sup:
        def __init__(self):
            self.subs = []

        def submit(self, worker, cand):
            self.subs.append(cand)
            return SimpleNamespace(value="accepted")

    sup = _Sup()
    rt = SimpleNamespace(buffer=_Buf(), worker=SimpleNamespace(),
                         spec=SimpleNamespace(local_id=1))
    r = StreamRunner.__new__(StreamRunner)
    r.supervisor = sup
    r.broker = SimpleNamespace(pending_by_camera=lambda: {})
    r.broker_v2 = False
    r._runtime_for = lambda cam: rt
    r._hq_history_seen = {}
    r._hq_history_seq = 0
    r._hq_history_counts = {"delivered": 0, "accepted": 0, "other": 0}
    jpeg = b"\xff\xd8\xff\xd9"
    hf = HistoryFrame(
        camera_id="15", local_id=1, capture_ts=100.0, capture_mono=1.0,
        pts=None, clock_uncertainty_s=0.1, jpeg=jpeg, width=64, height=64,
        packet_seq=1, keyframe_seq=2, codec="h264", source_size=(128, 96),
        association={"state": "unique", "method": "scale"},
        faces=(),
        request_id="r1", event_id="e1", session_key="1:15:7", track_id="7",
        window_start=99.0, window_end=103.0, crop_roi=(0.1, 0.1, 0.5, 0.5),
        crop_px=(10, 10, 74, 74), sha256="abc", treatment="original",
        score=1.0, face_bbox=(10, 10, 74, 74))
    req = PassRequest(
        request_id="r1", local_id=1, camera_id="15", event_id="e1",
        session_key="1:15:7", track_id="7", first_ts=100.0, last_ts=100.0,
        frame_idx=1, frame_sha256="h", frame_bytes=10,
        ref_size=(64, 48), roi_norm=(0.2, 0.2, 0.4, 0.4), samples=())
    r._on_hq_history_resolved(req, hf)
    assert len(sup.subs) == 1
    cand = sup.subs[0]
    assert cand.source == "hq_confirm"
    assert cand.hq_context["source_kind"] == "hq_history"
    assert cand.hq_context["frame_sha256"] == "abc"
    assert cand.hq_context["hq_active"] is True
    # Segundo aviso del mismo pase -> no duplica.
    r._on_hq_history_resolved(req, hf)
    assert len(sup.subs) == 1


# ===========================================================================
# D — OTRAS CORRECCIONES (flags, cobertura real)
# ===========================================================================

def test_D1_runtime_flags_incluye_hq_history(tmp_path, monkeypatch):
    from motor.core import runtime_flags as rf
    monkeypatch.setenv("RF_HQ_HISTORY", "1")
    monkeypatch.setenv("RF_HQ_HISTORY_WINDOW_S", "45")
    cfg = Config.from_env(str(tmp_path))
    path = rf.write_runtime_flags(str(tmp_path), role="pipeline",
                                  pid=os.getpid(), config=cfg)
    data = json.load(open(path, encoding="utf-8"))
    fl = data["flags"]
    assert fl.get("hq_history") == 1
    assert fl.get("hq_history_window_s", 0) >= 30
    assert fl.get("hq_history_require_geometry") in (0, 1)


def test_D2_cobertura_real_incluye_pasos_sin_evento_y_no_inventa(tmp_path):
    from motor.audit import cobertura_real as cr
    pases = [
        {"id": "p1", "camera_id": "15", "local_id": 1, "first_ts": 100.0,
         "last_ts": 101.0, "rostro_px": 20, "nitidez": "borrosa",
         "generacion": "g1", "bbox": [10, 10, 30, 30],
         "clip_ref": "/x/clip1.mp4", "frame_ref": 5, "detectado": True},
        # Paso con cara visible pero SIN evento -> debe incluirse.
        {"id": "p2", "camera_id": "15", "local_id": 1, "first_ts": 200.0,
         "last_ts": 201.0, "rostro_px": 14, "nitidez": "borrosa",
         "generacion": "g1", "bbox": [5, 5, 19, 19],
         "clip_ref": "/x/clip2.mp4", "frame_ref": 9, "detectado": True},
        {"id": "p3", "camera_id": "15", "local_id": 1, "first_ts": 300.0,
         "last_ts": 301.0, "rostro_px": 60, "nitidez": "nitida",
         "generacion": "g2", "bbox": [40, 40, 100, 100],
         "clip_ref": "/x/clip3.mp4", "frame_ref": 3, "detectado": True},
    ]
    eventos = [
        {"event_id": "e1", "camera_id": "15", "ts": 100.5, "evidencia": True,
         "identidad": "P1"},
        {"event_id": "e3", "camera_id": "15", "ts": 300.5, "evidencia": False,
         "evidencia_perdida_motivo": "sin_evidencia", "identidad": "P2"},
    ]
    res = cr.clasificar_cobertura(pases, eventos, tol_s=2.0)
    assert res["pases_observados"] == 3
    assert res["pases_sin_evento"] == 1  # p2 incluido, nunca excluido
    assert res["incluye_pasos_sin_evento"] is True
    assert res["perdidas_por_motivo"].get("sin_evento") == 1
    assert res["perdidas_por_motivo"].get("sin_evidencia") == 1
    assert res["pases_con_evidencia"] == 1
    # Exportación de banco (referencias, sin datos reales) y sin etiquetas
    # humanas -> cobertura_medida=False.
    bank = tmp_path / "banco.jsonl"
    cr.exportar_banco_anotacion(res["detalle"], str(bank))
    filas = cr.cargar_jsonl(str(bank))
    assert len(filas) == 3
    assert all(f["anotado_por_humano"] is False for f in filas)
    assert any(f["genero_evento"] is False for f in filas)
    rep = cr.informe(".", 1, pases=pases, eventos=eventos,
                     banco_path=str(bank))
    assert rep["cobertura_medida"] is False
    assert "humano" in rep["motivo"]
    assert rep["observacion_independiente"]["pases_sin_evento"] == 1
    # Comparación antes/después por generación.
    comp = cr.comparar_generaciones(
        {"pases_observados": 2, "pases_sin_evento": 2},
        {"pases_observados": 3, "pases_sin_evento": 1})
    assert comp["pases_sin_evento"]["delta"] == -1


def test_D5_trabajo_opcional_con_trickle_en_alto_nunca_critico():
    """V4.9 C04: AE/multiescala (camino opcional) no quedan bloqueados para
    siempre en governor ALTO (goteo acotado) y nunca se concede en CRÍTICO."""
    from motor.core.optional_path import OptionalMessage, OptionalWorker
    from motor.core.resource_governor import ResourceGovernor
    gov = ResourceGovernor(enabled=True)
    gov.estado = "ALTO"
    ejecutados = []
    w = OptionalWorker(lambda msg: ejecutados.append(msg.kind), governor=gov)
    m1 = OptionalMessage(kind="image_enhance", task_id="t1", priority=5,
                         mandatory=False, event_id="e", camera_id="15",
                         local_id=1, frame_idx=1, ts=100.0, payload={},
                         size_bytes=0, enqueued_at=0.0)
    m2 = OptionalMessage(kind="image_enhance", task_id="t2", priority=5,
                         mandatory=False, event_id="e", camera_id="15",
                         local_id=1, frame_idx=2, ts=101.0, payload={},
                         size_bytes=0, enqueued_at=0.0)
    r1 = w.submit(m1)
    assert r1 == "executed_inline" and ejecutados == ["image_enhance"]
    assert int(w.trickle_allowed) == 1
    # Segundo trabajo dentro del intervalo de goteo: denegado (acotado).
    assert w.submit(m2) == "dropped_governor"
    # En CRÍTICO nunca se concede goteo.
    gov.estado = "CRITICO"
    assert w.submit(OptionalMessage(
        kind="extra_search", task_id="t3", priority=5, mandatory=False,
        event_id="e", camera_id="15", local_id=1, frame_idx=3, ts=102.0,
        payload={}, size_bytes=0, enqueued_at=0.0)) == "dropped_governor"


def test_D4_readback_dimensiones_y_reintento_transitorio(tmp_path):
    """Reproduce `dimensiones_no_coinciden`, verifica el manifest del sidecar
    y acepta la carrera staging→final con reintento acotado (sin ocultar
    fallos definitivos)."""
    import cv2
    from motor.core import evidence_readback as er
    root = str(tmp_path)
    img = np.zeros((576, 704, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    jpeg = buf.tobytes()
    ev = os.path.join(root, "motor", "photo_evidence", "1", "15")
    os.makedirs(ev, exist_ok=True)
    p = os.path.join(ev, "b1d6c09f7d.jpg")
    with open(p, "wb") as fh:
        fh.write(jpeg)
    sc = {"foto_id": "b1d6c09f7d", "evidence_version": 1,
          "width": 704, "height": 576}
    with open(p + ".json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(sc))
    # 1) dimensiones esperadas distintas -> dimensiones_no_coinciden.
    r1 = er.readback_evidence(root, 1, "15", "b1d6c09f7d",
                              expected_dimensions=(1280, 720),
                              require_sidecar=True)
    assert r1["ok"] is False and r1["reason"] == "dimensiones_no_coinciden"
    # 2) dimensiones correctas -> ok.
    r2 = er.readback_evidence(root, 1, "15", "b1d6c09f7d",
                              expected_dimensions=(704, 576),
                              require_sidecar=True)
    assert r2["ok"] is True
    # 3) manifest del sidecar (sha256) incoherente -> sidecar_incoherente.
    with open(p + ".json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(sc, sha256="deadbeef")))
    r3 = er.readback_evidence(root, 1, "15", "b1d6c09f7d",
                              require_sidecar=True)
    assert r3["ok"] is False and r3["reason"] == "sidecar_incoherente"
    # 4) sidecar aparece tras el primer intento -> reintento acotado lo acepta.
    sc_ok = dict(sc, sha256=hashlib.sha256(jpeg).hexdigest(),
                 bytes=len(jpeg), correlation_id="b1d6c09f7d",
                 foto_id_final=94316)
    os.unlink(p + ".json")

    def _delayed():
        time.sleep(0.09)
        with open(p + ".json", "w", encoding="utf-8") as fh:
            fh.write(json.dumps(sc_ok))

    th = threading.Thread(target=_delayed)
    th.start()
    r4 = er.readback_evidence(root, 1, "15", "b1d6c09f7d",
                              require_sidecar=True, retries=6,
                              retry_delay_s=0.05)
    th.join()
    assert r4["ok"] is True and int(r4["attempts"]) >= 2
    # 5) fallo definitivo se reporta (nunca se oculta).
    r5 = er.readback_evidence(root, 1, "15", "noexiste",
                              require_sidecar=True, retries=1,
                              retry_delay_s=0.01)
    assert r5["ok"] is False and r5["reason"] == "jpeg_ausente"
    assert int(r5["attempts"]) == 2


def test_D3_cobertura_real_agrupa_pases_y_muestrea_con_detector():
    from motor.audit import cobertura_real as cr
    obs = [
        {"camera_id": "15", "ts": 100.0, "bbox": [10, 10, 30, 30],
         "face_px": 20, "nitidez": "borrosa", "generacion": "g1"},
        {"camera_id": "15", "ts": 100.4, "bbox": [11, 10, 31, 31],
         "face_px": 21, "nitidez": "borrosa", "generacion": "g1"},
        {"camera_id": "15", "ts": 105.0, "bbox": [10, 10, 30, 30],
         "face_px": 20, "nitidez": "borrosa", "generacion": "g1"},
    ]
    pases = cr.agrupar_en_pases(obs, gap_s=1.0)
    assert len(pases) == 2
    assert pases[0]["rostro_px"] == 21.0
