#!/usr/bin/env python3
"""V4.10: sensibilidad sobre rutas productivas, no metadatos inyectados."""
from __future__ import annotations

import shutil
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.history_source import NativeJpegHistorySource
from motor.core.hq_frame_provider import FFmpegPacketTap
from motor.core.hq_history import (
    PassRequest,
    TrackSample,
    asociar_caras_global,
    calibrar_geometria,
)
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker


def _encoded_ts(tmp_path, codec: str):
    encoder = "libx264" if codec == "h264" else "libx265"
    out = tmp_path / f"real-{codec}.ts"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc=size=96x64:rate=5:duration=1.2", "-an",
        "-c:v", encoder, "-bf", "0", "-g", "5", "-f", "mpegts", str(out),
    ]
    try:
        subprocess.run(cmd, check=True, timeout=30)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pytest.skip(f"{encoder} no disponible")
    return out


@pytest.mark.parametrize("codec", ["h264", "h265"])
def test_packet_tap_demux_real_con_pts_dts_time_base_y_codec(tmp_path, codec):
    """Cruza contenedor->demux real; no llama _procesar con item['pts'] falso."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg no disponible")
    source = _encoded_ts(tmp_path, codec)
    seen = []
    tap = FFmpegPacketTap(str(source), lambda pkt, detected, params:
                          seen.append((pkt, detected, params)),
                          recv_clock=lambda: 1000.0)
    tap.demux_once()
    assert len(seen) >= 3
    assert {detected for _, detected, _ in seen} == {codec}
    assert all(pkt.pts is not None and pkt.dts is not None for pkt, _, _ in seen)
    assert all(pkt.time_base is not None for pkt, _, _ in seen)
    deltas = [seen[i + 1][0].ts - seen[i][0].ts
              for i in range(len(seen) - 1)]
    assert any(abs(d - 0.2) < 0.03 for d in deltas)
    assert tap.stats["pts_reales"] == len(seen)
    assert tap.stats["pts_sinteticos"] == 0


def _jpeg():
    import cv2
    ok, buf = cv2.imencode(".jpg", np.zeros((16, 16, 3), np.uint8))
    assert ok
    return buf.tobytes()


def test_cadencia_y_hueco_no_se_publican_como_incertidumbre():
    src = NativeJpegHistorySource(camera_id="1", window_s=30,
                                  clock=lambda: 1000.0)
    src.max_fps = 1000.0
    src.append_jpeg(_jpeg(), 10.0)
    src.append_jpeg(_jpeg(), 10.2)
    src.append_jpeg(_jpeg(), 11.4)
    snap = src.snapshot_decodificable_detalle(10.0, 11.4)
    frames = snap["jpeg_frames"]
    # La incertidumbre es la cota de cuantización (intervalo real), nunca 0.5.
    assert frames[0]["clock_uncertainty_s"] is None
    assert frames[1]["clock_uncertainty_s"] == pytest.approx(0.2)
    assert frames[2]["clock_uncertainty_s"] == pytest.approx(1.2)
    assert frames[1]["capture_interval_s"] == pytest.approx(0.2)
    assert frames[2]["capture_interval_s"] == pytest.approx(1.2)
    assert snap["max_gap_s"] == pytest.approx(1.2)
    assert all(f["clock_uncertainty_s"] != 0.5 for f in frames)


def _req(name, x0, x1, *, reverse=False):
    a, b = ((x1, x0) if reverse else (x0, x1))
    return PassRequest(
        request_id=name, local_id=1, camera_id="1", event_id=name,
        session_key=f"1:1:{name}", track_id=name, first_ts=0.0, last_ts=1.0,
        frame_idx=1, frame_sha256="x", frame_bytes=1, ref_size=(100, 100),
        roi_norm=(a, 0.1, a + 0.15, 0.5),
        samples=(TrackSample(0.0, (a, 0.1, a + 0.15, 0.5)),
                 TrackSample(1.0, (b, 0.1, b + 0.15, 0.5))))


def test_asociacion_global_es_uno_a_uno_y_rechaza_cruce():
    geom = calibrar_geometria((100, 100), (100, 100), source_profile="same_framing")
    left = _req("L", 0.1, 0.7)
    right = _req("R", 0.7, 0.1)
    faces = [{"bbox": [12, 12, 25, 45]}, {"bbox": [72, 12, 85, 45]}]
    result = asociar_caras_global([left, right], faces, (100, 100), geom,
                                  t=0.5)
    assert result["L"]["state"] == "ambiguous"
    assert result["R"]["state"] == "ambiguous"
    assert result["L"]["reason"] == "cruce_trayectorias"


def test_asociacion_global_no_reutiliza_una_cara():
    geom = calibrar_geometria((100, 100), (100, 100), source_profile="same_framing")
    a = _req("A", 0.1, 0.2)
    b = _req("B", 0.12, 0.22)
    result = asociar_caras_global(
        [a, b], [{"bbox": [18, 12, 30, 45]}], (100, 100), geom, t=0.5)
    assert result["A"]["state"] == "ambiguous"
    assert result["B"]["state"] == "ambiguous"
    assert result["A"]["reason"] == "asignacion_global_ambigua"


def _textured(w, h, seed=0):
    import cv2
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 255, size=(h, w, 3), dtype=np.uint8)
    img = cv2.GaussianBlur(img, (3, 3), 0)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return img, buf.tobytes()


def test_geometria_solo_por_aspecto_se_rechaza_sin_capacidad():
    """AC05: mismo aspect NO demuestra mismo encuadre."""
    assert calibrar_geometria((640, 360), (1920, 1080)) is None
    # Con capacidad DECLARADA (misma base/motivo) sí se admite escala pura.
    g = calibrar_geometria(
        (640, 360), (1920, 1080),
        source_profile={"same_framing": True,
                        "basis": "perfil_camara_mismo_encuadre"})
    assert g is not None and g["method"] == "scale"
    assert g["profile_basis"] == "perfil_camara_mismo_encuadre"


def test_geometria_por_homografia_no_degenerada_con_par_real():
    """Mismo aspect con encuadre desplazado: exige homografía validada."""
    import cv2
    sub, _ = _textured(160, 90, seed=7)
    # main 16:9 más grande con la escena desplazada/escalada (crop distinto).
    big = cv2.resize(sub, (480, 270), interpolation=cv2.INTER_LINEAR)
    main = big[60:270, 80:480 - 80][:, :].copy()
    main = cv2.resize(main, (480, 270))
    _, sj = cv2.imencode(".jpg", sub)
    _, mj = cv2.imencode(".jpg", main)
    g = calibrar_geometria(
        (160, 90), (480, 270), sub_jpeg=sj.tobytes(), main_jpeg=mj.tobytes())
    # Si hay correspondencia suficiente debe ser homografía (nunca "scale" por
    # aspect); si no se valida, None (rechazo conservador).
    assert g is None or g["method"] == "homography"
    if g is not None:
        assert g["validated"] is True and g["inliers"] >= 12


class _ReadyZone:
    ready = True

    def zones(self):
        return [(0.0, 0.0, 0.2, 0.2)]


def test_hq_confirm_ignora_zonas_y_no_las_aprende(tmp_path):
    """Ruta _process_candidate real: frame completo y cero mutación de zonas."""
    cfg = Config()
    calls = {"low": 0, "save": 0}
    # Lado 70 px >= escalate_face_side (48): no entra en escalado; el objetivo
    # es aislar la ruta de zonas, no la segunda pasada multiescala.
    face = SimpleNamespace(bbox=(20, 10, 90, 60), det_score=0.95,
                           embedding=np.ones(4, np.float32), pose=None)
    import cv2
    img = np.zeros((64, 96, 3), np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    worker = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0, pending_by_camera=lambda: {},
                               stats=lambda: {}),
        supervisor=SimpleNamespace(complete_with=lambda *a, **k: None),
        buffer_for=lambda c: SimpleNamespace(jpeg=buf.tobytes()),
        release=lambda *a: None, store=None, cfg=cfg, sink=None, identity=None,
        review_root=str(tmp_path), local_id=1, generation="g",
        facezones_for=lambda cam: _ReadyZone(),
        facezones_save=lambda *a: calls.__setitem__("save", calls["save"] + 1),
        clock=lambda: 100.0)
    worker.decode = lambda raw: cv2.imdecode(
        np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    worker.analyze_low = lambda frame: (
        calls.__setitem__("low", calls["low"] + 1) or [face])
    worker._handle = lambda *a, **k: None
    worker._pending_extra_regions = lambda *a, **k: []
    cand = FrameCandidate(
        candidate_id="hq", event_id="e", local_id=1, camera_id="1",
        frame_idx=2000001, frame_ts=100.0, bucket_idx=0, quality=0,
        motion_ratio=0, priority=2, reasons=("hq_confirm",),
        source="hq_confirm", roi=(0.7, 0.7, 0.9, 0.9),
        hq_context={"association": {"state": "unique"}, "crop_roi": [0, 0, 1, 1]})
    worker._select_hq_face = lambda faces, ctx, frame: 0
    worker._process_candidate(cand)
    assert calls["low"] == 1
    assert calls["save"] == 0
    assert worker._zones_pending.get("1", 0) == 0


def test_geometria_misma_resolucion_es_identidad_demostrable():
    """Mismo tamaño exacto (MJPEG sub=main): escala 1.0 sin asumir encuadre."""
    g = calibrar_geometria((640, 360), (640, 360))
    assert g is not None and g["method"] == "scale"
    assert g["sx"] == 1.0 and g["sy"] == 1.0
    assert g["profile_basis"] == "misma_resolucion"
    # Tamaños distintos con igual aspecto siguen exigiendo prueba declarada.
    assert calibrar_geometria((320, 180), (640, 360)) is None


def test_fuente_mjpeg_nativa_declara_mismo_encuadre():
    from motor.core.hq_history import HistoryConfig, MainHistoryService
    svc = MainHistoryService(start_worker=False,
                             cfg=HistoryConfig(enabled=True))
    svc.start([{"camera_id": "m1", "local_id": 1,
                "url": "http://bridge:8111/c/1"}])
    try:
        prof = svc._specs["m1"].get("source_profile")
        assert isinstance(prof, dict) and prof.get("same_framing") is True
        assert prof.get("basis") == "fuente_native_jpeg_unica"
    finally:
        svc.stop()
