#!/usr/bin/env python3
"""RF V4.10 — D02: fuente histórica MJPEG (ojos) + admisión por capacidades.

V4.9: ojos (HTTP MJPEG) tenía buffers pero ninguna fuente que los alimentara
(taps=0, sin_tap=True, buffer_vacio). Aquí se prueba:
  - NativeJpegHistorySource (búfer JPEG nativo real, acotado y tolerante);
  - selección automática por capacidades (HTTP->jpeg, RTSP->comprimido);
  - ingest_jpeg por la conexión existente (sin tap/segunda conexión);
  - recuperación REAL de un pase pasado con el decoder JPEG real;
  - estados de admisión (source_unavailable, without_history, window_expired,
    stale_source, waiting_source_warmup).
"""
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.history_source import (JpegHistoryEntry,
                                       NativeJpegHistorySource,
                                       source_kind_for_url)
from motor.core.hq_history import HistoryConfig, MainHistoryService, PassRequest


def _img(w=96, h=72, fill=40):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :] = fill
    img[10:60:3, 10:90:3] = 200
    return img


def _jpeg(img=None, q=90):
    import cv2
    img = _img() if img is None else img
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])
    assert ok
    return buf.tobytes()


class _Clock:
    def __init__(self, now):
        self.now = float(now)

    def __call__(self):
        return self.now


def _svc(spec, *, clock, analyzer=None, extra_specs=None):
    taps = []
    delivered = []
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        clock_tol_s=0.9, require_geometry=True,
                        post_wait_max_s=0.0)
    svc = MainHistoryService(
        on_candidate=lambda req, hf: delivered.append((req, hf)),
        decoder=lambda *a, **k: [], analyzer=analyzer, clock=clock, cfg=cfg,
        start_worker=True,
        tap_factory=lambda url, on_packet, name="x": SimpleNamespace(
            start=lambda: taps.append(name), stop=lambda: None))
    def _decl(d):
        return ({**d, "same_framing": True,
                 "same_framing_basis": "perfil_declarado_test"}
                if isinstance(d, dict) else d)
    specs = [_decl(spec)] + [_decl(x) for x in (extra_specs or [])]
    svc.start(specs)
    return svc, taps, delivered


# ---------------------------------------------------------------------------
# Selección por capacidades
# ---------------------------------------------------------------------------

def test_source_kind_por_capacidades():
    assert source_kind_for_url("rtsp://h/stream?subtype=1") == "compressed_rtsp"
    assert source_kind_for_url("http://127.0.0.1:8111/camaraip/stream") \
        == "native_jpeg"
    assert source_kind_for_url("https://bridge/x") == "native_jpeg"
    assert source_kind_for_url("udp://x") == "unknown"


# ---------------------------------------------------------------------------
# NativeJpegHistorySource
# ---------------------------------------------------------------------------

def test_jpeg_source_ignora_truncados_y_cuenta():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  budget_bytes=8 * 1024 * 1024)
    r = src.append_jpeg(b"\xff\xd8\xff", 100.0)
    assert r["ok"] is False and r["motivo"] == "jpeg_truncado"
    ok = src.append_jpeg(_jpeg(), 100.0)
    assert ok["ok"] is True
    stats = src.stats()
    assert stats["rejected_truncated"] == 1 and stats["accepted"] == 1
    assert stats["width"] > 0 and stats["height"] > 0


def test_jpeg_source_snapshot_ok_y_waiting_tail():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    for i in range(5):
        src.append_jpeg(_jpeg(), 100.0 + i)
    det = src.snapshot_decodificable_detalle(100.0, 104.0)
    assert det["ok"] is True
    assert len(det["jpeg_frames"]) == 5
    assert det["keyframe_seq"] == det["jpeg_frames"][0]["sequence"]
    assert det["codec"] == "mjpeg"
    # Ventana futura: la cola aún no alcanza t1 -> waiting_tail.
    det2 = src.snapshot_decodificable_detalle(100.0, 130.0)
    assert det2["ok"] is False and det2["motivo"] == "waiting_tail"


def test_jpeg_source_ventana_y_presupuesto():
    src = NativeJpegHistorySource(camera_id="c1", window_s=10.0,
                                  budget_bytes=1 * 1024 * 1024,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    for i in range(40):
        src.append_jpeg(_jpeg(), 100.0 + i)
    idx = src.indice()
    # ventana 10 s -> lo antiguo se va; entradas acotadas
    assert idx["span_s"] <= 10.5
    assert 1 <= idx["packets"] <= 12


def test_jpeg_source_rate_limit_preserva_observaciones():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0)
    src.max_fps = 1.0
    r1 = src.append_jpeg(_jpeg(), 100.0)
    r2 = src.append_jpeg(_jpeg(), 100.2)  # delta 0.2s < 1/1fps -> limite
    r3 = src.append_jpeg(_jpeg(), 101.0)  # 1s despues -> aceptado
    assert r1["ok"] is True
    assert r2["ok"] is False and r2["motivo"] == "rate_limit"
    assert r3["ok"] is True


def test_jpeg_source_reconecta_epoch_no_mezcla():
    """V4.10 (AC02/C): una reconexión abre nueva época y el snapshot NUNCA
    mezcla paquetes de dos épocas. (Antes se aceptaba la mezcla.)"""
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    src.append_jpeg(_jpeg(), 100.0)
    ep1 = src.indice()["epoch"]
    src.reconectar()
    src.append_jpeg(_jpeg(), 101.0)
    assert src.indice()["epoch"] == ep1 + 1
    # Ventana que cruza la reconexión (100 epoch1 + 101 epoch2) -> rechazo.
    det_mix = src.snapshot_decodificable_detalle(100.0, 101.0)
    assert det_mix["ok"] is False
    assert det_mix["motivo"] == "epoch_mixta"
    # Ventana dentro de una sola época -> ok.
    det_ok = src.snapshot_decodificable_detalle(101.0, 101.0)
    assert det_ok["ok"] is True


# ---------------------------------------------------------------------------
# AC01/A — original MJPEG: no declarar "nativo" sobre bytes recodificados
# ---------------------------------------------------------------------------

def test_mjpeg_reencoded_no_se_declara_nativo():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    src.append_jpeg(_jpeg(), 100.0, reencoded=True)
    src.append_jpeg(_jpeg(), 101.0)
    d = src.snapshot_decodificable_detalle(100.0, 101.0)
    assert d["ok"] is True
    kinds = {f["sequence"]: f["source_kind"] for f in d["jpeg_frames"]}
    reencoded = [f for f in d["jpeg_frames"] if f.get("reencoded")]
    natives = [f for f in d["jpeg_frames"] if not f.get("reencoded")]
    assert len(reencoded) == 1 and reencoded[0]["source_kind"] == \
        "reencoded_ndarray_jpeg"
    assert len(natives) == 1 and natives[0]["source_kind"] == \
        "native_source_jpeg"
    # El contador global separa nativo vs recodificado (procedencia honesta).
    st = src.stats()
    assert st["reencoded"] == 1 and st["native"] == 1
    assert kinds  # sanity


def test_decoder_propaga_source_kind_reencoded():
    from motor.core.hq_frame_provider import decodificar_ventana_jpeg
    jpg = _jpeg()
    pkg = {"jpeg_frames": [{
        "jpeg": jpg, "capture_ts": 100.0, "sequence": 1,
        "clock_uncertainty_s": 0.25,
        "source_kind": "reencoded_ndarray_jpeg", "source_epoch": 2}]}
    out = decodificar_ventana_jpeg(pkg, 99.0, 101.0)
    assert out and out[0]["source_kind"] == "reencoded_ndarray_jpeg"
    assert out[0]["incertidumbre_s"] == 0.25


def test_decoder_no_inventa_incertidumbre_ausente():
    from motor.core.hq_frame_provider import decodificar_ventana_jpeg
    pkg = {"jpeg_frames": [{
        "jpeg": _jpeg(), "capture_ts": 100.0, "sequence": 1,
        "clock_uncertainty_s": None, "source_kind": "native_source_jpeg"}]}
    out = decodificar_ventana_jpeg(pkg, 99.0, 101.0)
    assert out and out[0]["incertidumbre_s"] is None


# ---------------------------------------------------------------------------
# AC02/D — incertidumbre MJPEG MEDIDA (no 0.5 fijo)
# ---------------------------------------------------------------------------

def test_mjpeg_incertidumbre_medida_por_intervalo():
    """AC02: la CADENCIA entre capturas no es incertidumbre del reloj.

    El intervalo real se publica como ``capture_interval_s``; la incertidumbre
    permanece ``None`` si no se aporta una medida real (nunca 0.5 inventado).
    """
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    src.append_jpeg(_jpeg(), 100.0)   # sin predecesor -> desconocida
    src.append_jpeg(_jpeg(), 100.25)  # intervalo real 0.25 s
    src.append_jpeg(_jpeg(), 100.50)  # intervalo real 0.25 s
    d = src.snapshot_decodificable_detalle(100.0, 100.5)
    assert d["ok"] is True
    unc = [f["clock_uncertainty_s"] for f in d["jpeg_frames"]]
    intervalos = [f["capture_interval_s"] for f in d["jpeg_frames"]]
    # Cota de cuantización en dominio de llegada: error <= intervalo real.
    assert unc[0] is None                    # primer frame: desconocida
    assert abs(unc[1] - 0.25) < 1e-6
    assert abs(unc[2] - 0.25) < 1e-6
    assert intervalos[0] is None
    assert abs(intervalos[1] - 0.25) < 1e-6  # cadencia medida
    assert abs(intervalos[2] - 0.25) < 1e-6
    assert all(u != 0.5 for u in unc if u is not None)
    assert src.stats()["uncertainty_arrival_bound"] >= 2


def test_mjpeg_incertidumbre_explicita_se_conserva():
    """Solo una incertidumbre aportada por la fuente se publica como tal."""
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    src.append_jpeg(_jpeg(), 100.0, clock_uncertainty_s=0.08)
    src.append_jpeg(_jpeg(), 100.2, clock_uncertainty_s=0.08)
    d = src.snapshot_decodificable_detalle(100.0, 100.2)
    assert d["ok"] is True
    unc = [f["clock_uncertainty_s"] for f in d["jpeg_frames"]]
    assert all(abs(u - 0.08) < 1e-6 for u in unc)


# ---------------------------------------------------------------------------
# AC03/B — snapshot JPEG aplica huecos e inicio truncado
# ---------------------------------------------------------------------------

def test_jpeg_snapshot_rechaza_inicio_truncado():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    for i in range(5):
        src.append_jpeg(_jpeg(), 110.0 + i)   # empieza en 110
    # Ventana pedida desde 100: inicio no cubierto -> head_evicted.
    det = src.snapshot_decodificable_detalle(100.0, 114.0)
    assert det["ok"] is False
    assert det["motivo"] in ("head_evicted", "head_truncado")


def test_jpeg_snapshot_aplica_max_gap():
    src = NativeJpegHistorySource(camera_id="c1", window_s=45.0,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    # Hueco interno grande entre 100 y 112 pero cola cubre el final 115.
    for t in (100.0, 101.0, 112.0, 113.0, 114.0, 115.0):
        src.append_jpeg(_jpeg(), t)
    det = src.snapshot_decodificable_detalle(100.0, 115.0, max_gap_s=3.0)
    assert det["ok"] is False
    assert det["motivo"] == "hueco_captura"


# ---------------------------------------------------------------------------
# Integración: HTTP -> fuente JPEG + recuperación REAL del pase
# ---------------------------------------------------------------------------

def test_http_spec_crea_fuente_jpeg_sin_tap_ni_conexion():
    clk = _Clock(1000.0)
    specs = [{"camera_id": "1", "local_id": 1, "url": "http://b:8111/c/1"}]
    svc, taps, delivered = _svc(specs[0], clock=clk)
    try:
        assert len(taps) == 0              # ninguna conexión/tap nueva
        assert "1" in svc.jpeg_sources
        assert svc.por_camara["1"]["source_kind"] == "native_jpeg"
    finally:
        svc.stop()


def test_inventario_mixto_rtsp_y_mjpeg():
    clk = _Clock(1000.0)
    http = {"camera_id": "1", "local_id": 1, "url": "http://b:8111/c/1"}
    rtsp = {"camera_id": "2", "local_id": 1,
            "url": "rtsp://h/stream?channel=2&subtype=1"}
    svc, taps, _ = _svc(http, clock=clk, extra_specs=[rtsp])
    try:
        assert "1" in svc.jpeg_sources and "2" not in svc.jpeg_sources
        assert svc.por_camara["1"]["source_kind"] == "native_jpeg"
        assert svc.por_camara["2"]["source_kind"] == "compressed_rtsp"
        assert "2" in svc.taps
        assert len(taps) == 1
    finally:
        svc.stop()


def test_pase_mjpeg_recuperado_con_decoder_real():
    clk = _Clock(1000.0)
    spec = {"camera_id": "1", "local_id": 1, "url": "http://b:8111/c/1"}
    img = _img(w=96, h=72)
    face = {"bbox": [20, 16, 60, 56], "det_score": 0.9}

    def analyzer(im):
        return [face]

    svc, _taps, delivered = _svc(spec, clock=clk, analyzer=analyzer)
    try:
        svc.jpeg_sources["1"].max_fps = 1000.0
        # Alimentar 45 s de frames recientes del pase hasta t=1000.
        for i in range(46):
            svc.ingest_jpeg("1", _jpeg(img), 955.0 + i)
        # Pase en [990, 991] (hace ~10 s) -> debe recuperarse del búfer.
        req = PassRequest(
            request_id="r-mjpeg", local_id=1, camera_id="1", event_id="e1",
            session_key="1:1:7", track_id="7", first_ts=990.0, last_ts=991.0,
            frame_idx=1, frame_sha256="h" * 64, frame_bytes=100,
            ref_size=(96, 72), roi_norm=(0.15, 0.2, 0.65, 0.8), samples=())
        res = svc.submit(req)
        assert res["admitted"] is True
        deadline = time.time() + 5.0
        while not delivered and time.time() < deadline:
            time.sleep(0.02)
        assert delivered, "el pase MJPEG no se recuperó del búfer"
        _rq, hf = delivered[0]
        assert hf.camera_id == "1"
        assert hf.frame_source_kind == "native_source_jpeg"
        assert hf.keyframe_seq is not None      # secuencia real de la fuente
        assert hf.codec == "mjpeg"
        assert len(hf.jpeg) > 0
        assert svc.counters.get("hq_frames_decoded", 0) >= 1
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# Estados de admisión (D02.3)
# ---------------------------------------------------------------------------

def test_admision_rechaza_estados_imposibles():
    clk = _Clock(1000.0)
    spec = {"camera_id": "1", "local_id": 1, "url": "http://b:8111/c/1"}

    def req(cid, first, last, rid):
        return PassRequest(
            request_id=rid, local_id=1, camera_id=cid, event_id="e",
            session_key=f"1:{cid}:{rid}", track_id="1", first_ts=first,
            last_ts=last, frame_idx=1, frame_sha256="h", frame_bytes=1,
            ref_size=(96, 72), roi_norm=(0.1, 0.1, 0.5, 0.5), samples=())

    svc, _taps, _d = _svc(spec, clock=clk)
    try:
        # Cámara desconocida -> rejected_source_unavailable.
        r0 = svc.submit(req("nope", 990.0, 991.0, "a"))
        assert r0["status"] == "rejected_source_unavailable"
        # Búfer vacío y pase antiguo (reloj 1000, hace 60s) -> without_history.
        r1 = svc.submit(req("1", 940.0, 941.0, "b"))
        assert r1["status"] == "rejected_without_history"
        # Alimentar datos recientes 990..1000.
        svc.jpeg_sources["1"].max_fps = 1000.0
        for i in range(11):
            svc.ingest_jpeg("1", _jpeg(), 990.0 + i)
        # Ventana totalmente anterior a lo retenido (oldest=990) -> expired.
        r2 = svc.submit(req("1", 900.0, 901.0, "c"))
        assert r2["status"] == "rejected_window_expired"
        # Fuente envejecida: avanzar el reloj mucho -> stale_source.
        clk.now = 1200.0
        r3 = svc.submit(req("1", 1180.0, 1181.0, "d"))
        assert r3["status"] == "rejected_stale_source"
    finally:
        svc.stop()
