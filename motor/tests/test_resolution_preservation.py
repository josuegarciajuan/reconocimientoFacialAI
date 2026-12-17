"""Tests V3/F5: conservación de resolución original (análisis vs original).

Cubre: geometría análisis→original (error <= 1 px), bordes, relaciones de
aspecto, normalizado vs absoluto, recortes anidados sin doble ROI, ejemplo
2688×1520 / 672×380 / cara 24×30 → 96×120, cara original de 90 px no reducida
por el límite de inferencia, no recompresión, liberación de referencias,
presupuesto de memoria F2, HQ sin recorte destructivo y buffer aditivo.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from motor.core import frame_quality as fq
from motor.core import prefilter as pf
from motor.core import stream_buffer as sb
from motor.core.hq_capture import HQCaptureManager
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.stream_buffer import (BufferedFrame, NativeResolutionFrame,
                                      ResolutionReferenceStore,
                                      StreamRingBuffer, compose_geometry,
                                      scale_factors, transform_box_to_original,
                                      transform_points_to_original)


# ---------------------------------------------------------------------------
# Geometría análisis ↔ original
# ---------------------------------------------------------------------------


def test_ejemplo_aceptacion_24x30_y_doble_roi():
    # Original 2688×1520; análisis /4 (672×380); cara 24×30 en análisis.
    original = np.zeros((1520, 2688, 3), dtype=np.uint8)
    analysis = np.zeros((380, 672, 3), dtype=np.uint8)
    native = NativeResolutionFrame(original=original,
                                   original_size=(2688, 1520),
                                   analysis=analysis,
                                   analysis_size=(672, 380),
                                   crop_origin=(0, 0),
                                   region_size=(2688, 1520))
    assert (native.scale_x, native.scale_y) == (4.0, 4.0)
    box = (100, 80, 124, 110)  # 24×30 en análisis
    orig = native.to_original_box(box)
    assert orig == pytest.approx((400.0, 320.0, 496.0, 440.0), abs=1e-6)
    w, h = orig[2] - orig[0], orig[3] - orig[1]
    assert round(w) == 96 and round(h) == 120
    # Puntos faciales transformados con el mismo factor.
    pts = native.to_original_points([(100, 80), (124, 110)])
    assert pts == pytest.approx([(400.0, 320.0), (496.0, 440.0)], abs=1e-6)
    # Recorte extraído DIRECTAMENTE del original con tamaño nativo.
    crop, meta = native.extract_face(box)
    assert crop.shape[:2] == (120, 96)
    assert meta["size_original"] == (96, 120)
    assert meta["antes_de_ampliar"] == (96, 120)
    assert meta["bbox_original"] == pytest.approx(
        (400.0, 320.0, 496.0, 440.0), abs=1e-6)
    # Inversa coherente.
    assert native.to_analysis_box(orig) == pytest.approx(box, abs=1e-6)


def test_transformaciones_cuatro_bordes_y_relaciones_aspecto():
    # Relación 3:2 (1920×1080 / 640×480 → sx=3, sy=2.25)
    kwargs = dict(analysis_size=(640, 480), original_size=(1920, 1080))
    cases = [
        ((0, 10, 20, 40), (0.0, 22.5, 60.0, 90.0)),        # borde izq
        ((620, 400, 640, 480), (1860.0, 900.0, 1920.0, 1080.0)),  # sup? der/inf
        ((0, 0, 640, 10), (0.0, 0.0, 1920.0, 22.5)),        # borde superior
        ((10, 470, 30, 480), (30.0, 1057.5, 90.0, 1080.0)),  # borde inferior
    ]
    for box, esperado in cases:
        got = transform_box_to_original(box, **kwargs)
        for g, e in zip(got, esperado):
            assert abs(g - e) <= 1.0
    # Relación 16:9 (1280×720 / 640×360 → 2,2)
    kw2 = dict(analysis_size=(640, 360), original_size=(1280, 720))
    assert transform_box_to_original((10, 20, 30, 40), **kw2) == \
        pytest.approx((20.0, 40.0, 60.0, 80.0), abs=1e-6)
    # Coordenadas fuera de borde se recortan (clamp) a los límites originales.
    out = transform_box_to_original((-50, -20, 700, 500), **kwargs)
    assert out[0] >= 0.0 and out[1] >= 0.0
    assert out[2] <= 1920.0 and out[3] <= 1080.0
    # Margen configurable expande en espacio original y no sale del original.
    m = transform_box_to_original((100, 100, 200, 200), margin=0.1,
                                  **kwargs)
    assert m == pytest.approx((270.0, 202.5, 630.0, 472.5), abs=1e-6)
    m_edge = transform_box_to_original((0, 0, 100, 100), margin=0.5, **kwargs)
    assert m_edge[0] == 0.0 and m_edge[1] == 0.0


def test_coordenadas_normalizadas_y_absolutas_equivalentes():
    kw = dict(analysis_size=(640, 480), original_size=(1920, 1080))
    absoluta = (160, 120, 320, 360)
    normalizada = (0.25, 0.25, 0.5, 0.75)
    a = transform_box_to_original(absoluta, **kw)
    b = transform_box_to_original(normalizada, normalized=True, **kw)
    for va, vb in zip(a, b):
        assert abs(va - vb) <= 1.0
    pts_abs = [(10.0, 20.0), (300.0, 200.0)]
    pts_norm = [(10 / 640.0, 20 / 480.0), (300 / 640.0, 200 / 480.0)]
    pa = transform_points_to_original(pts_abs, **kw)
    pn = transform_points_to_original(pts_norm, normalized=True, **kw)
    for (xa, ya), (xn, yn) in zip(pa, pn):
        assert abs(xa - xn) <= 1.0 and abs(ya - yn) <= 1.0


def test_recortes_anidados_sin_doble_aplicacion_de_roi():
    original = np.zeros((900, 1200, 3), dtype=np.uint8)
    analysis1 = np.zeros((450, 600, 3), dtype=np.uint8)
    outer = NativeResolutionFrame.from_original(
        original, analysis=analysis1, frame_ts=1.0, stream_source="cam")
    assert (outer.scale_x, outer.scale_y) == (2.0, 2.0)
    # Segundo nivel: recorte de analysis1 (600×450) de 200×200 reescalado a 100×100.
    inner = NativeResolutionFrame.from_crop(
        analysis1, (100, 50, 300, 250), analysis_size=(100, 100))
    assert inner.original_size == (600, 450)
    assert inner.crop_origin == (100.0, 50.0)
    assert inner.region_size == (200.0, 200.0)
    assert (inner.scale_x, inner.scale_y) == (2.0, 2.0)
    comp = compose_geometry({
        "analysis_size": outer.analysis_size,
        "original_size": outer.original_size,
        "region_size": outer.region_size,
        "crop_origin": outer.crop_origin,
        "scale_x": outer.scale_x, "scale_y": outer.scale_y,
    }, {
        "analysis_size": inner.analysis_size,
        "original_size": inner.original_size,
        "region_size": inner.region_size,
        "crop_origin": inner.crop_origin,
        "scale_x": inner.scale_x, "scale_y": inner.scale_y,
    })
    assert comp["scale_x"] == 4.0 and comp["scale_y"] == 4.0
    assert comp["crop_origin"] == (200.0, 100.0)
    # Caja (10,10)-(20,20) en análisis interno → origen (240,140)-(280,180).
    box_orig = transform_box_to_original(
        (10, 10, 20, 20), analysis_size=comp["analysis_size"],
        original_size=comp["original_size"],
        region_size=comp["region_size"], crop_origin=comp["crop_origin"])
    assert box_orig == pytest.approx((240.0, 140.0, 280.0, 180.0), abs=1e-6)
    # Si el ROI se aplicara dos veces el origen sería 200+100*2*... != esperado.
    assert box_orig[0] != pytest.approx(200.0 + (10 + 100) * 4.0, abs=1e-6)


def test_prefilter_analysis_image_no_modifica_original():
    original = np.arange(1520 * 2688, dtype=np.uint32).reshape(1520, 2688)
    original = (original % 251).astype(np.uint8)
    copia = original.copy()
    analisis = sb.analysis_image(original, exact_size=(672, 380))
    assert analisis.shape[:2] == (380, 672)
    assert np.array_equal(original, copia)  # original intacto
    analisis640 = sb.analysis_image(original, max_side=640)
    assert max(analisis640.shape[:2]) <= 640
    nf = pf.prepare_analysis_and_original(
        original, exact_analysis_size=(672, 380), frame_ts=12.5,
        stream_source="stream:14", frame_id="c1")
    assert nf.original is original
    assert nf.analysis.shape[:2] == (380, 672)
    assert nf.frame_ts == 12.5 and nf.stream_source == "stream:14"
    assert nf.frame_id == "c1"
    # 4× exacto
    assert scale_factors(nf.analysis_size, nf.original_size) == (4.0, 4.0)


def test_cara_original_90px_no_se_guarda_a_30px_por_limite_inferencia():
    # Original 4000×3000; el análisis se limita a 640 (lado mayor).
    original = np.zeros((3000, 4000, 3), dtype=np.uint8)
    native = NativeResolutionFrame.from_original(
        original, analysis_max_side=640)
    aw, ah = native.analysis_size
    assert max(aw, ah) == 640
    # Una cara de 90 px en el ORIGINAL mide 90*640/4000 = 14.4 px en análisis.
    esperado = 90.0
    lado_analisis = esperado * (aw / 4000.0)
    box = (100.0, 100.0, 100.0 + lado_analisis, 100.0 + lado_analisis)
    crop, meta = native.extract_face(box)
    w, h = meta["size_original"]
    assert abs(w - esperado) <= 1.5 and abs(h - esperado) <= 1.5
    assert w > 30 and h > 30
    assert crop.shape[1] == w and crop.shape[0] == h
    # No se reescala el original: su forma sigue igual.
    assert original.shape[:2] == (3000, 4000)


# ---------------------------------------------------------------------------
# No recompresión, derivados diferenciados y liberación de referencias
# ---------------------------------------------------------------------------


def test_encode_crop_cachea_derivados_y_libera_referencias():
    original = np.zeros((200, 300, 3), dtype=np.uint8)
    llamadas = []

    def enc(crop):
        llamadas.append(crop.shape)
        return f"jpg-{crop.shape}".encode()

    native = NativeResolutionFrame.from_original(original, frame_id="f1")
    b1 = native.encode_crop((10, 10, 60, 80), encoder=enc, quality=95)
    b1b = native.encode_crop((10, 10, 60, 80), encoder=enc, quality=95)
    assert b1 == b1b and len(llamadas) == 1  # no recomprime dos veces
    b2 = native.encode_crop((100, 50, 170, 90), encoder=enc, quality=95)
    assert b2 != b1 and len(llamadas) == 2
    # Original y derivados bajo identificadores diferenciados.
    assert len(native.derived) == 2
    assert native.original is original and original.shape[:2] == (200, 300)
    # Distintos niveles de calidad generan derivados distintos.
    native.encode_crop((10, 10, 60, 80), encoder=enc, quality=80)
    assert len(native.derived) == 3
    rel = native.release()
    assert rel["derived_liberados"] == 3
    assert native.original is None and native.analysis is None
    assert native.derived == {}


def test_reference_store_libera_al_cerrar_evento_y_respeta_presupuesto(tmp_path):
    store = ResolutionReferenceStore(max_bytes=2 * 1024 * 1024)
    orig = np.zeros((100, 100, 3), dtype=np.uint8)
    nf1 = NativeResolutionFrame.from_original(orig, frame_id="f1")
    nf2 = NativeResolutionFrame.from_original(orig, frame_id="f2")
    assert store.add("f1", nf1, event_id="ev1") is True
    assert store.add("f2", nf2, event_id="ev1") is True
    assert store.bytes_en_uso() > 0
    assert set(store.activos()) == {"f1", "f2"}
    rel = store.release_event("ev1")
    assert rel["liberadas"] == 2
    assert store.bytes_en_uso() == 0 and store.activos() == []
    assert nf1.original is None and nf2.original is None

    # Presupuesto pequeño: rechaza cuando no cabe.
    store2 = ResolutionReferenceStore(
        max_bytes=np.zeros((100, 100, 3), dtype=np.uint8).nbytes)
    a = NativeResolutionFrame.from_original(orig)
    b = NativeResolutionFrame.from_original(orig)
    assert store2.add("a", a) is True
    assert store2.add("b", b) is False
    assert store2.rechazos == 1
    store2.release("a")
    assert store2.add("b", b) is True

    # Coordinación con PresupuestoGlobal de F2 (categoría decoded).
    pres = PresupuestoGlobal(str(tmp_path / "pres.json"),
                             limites={"buffer": 0, "decoded": 100000,
                                      "candidates": 0, "deferred": 0},
                             ttl_s=60)
    store3 = ResolutionReferenceStore(max_bytes=10 ** 9, presupuesto=pres,
                                      owner_id="test:f5")
    nbytes = np.zeros((100, 100, 3), dtype=np.uint8).nbytes
    nf3 = NativeResolutionFrame.from_original(np.zeros((100, 100, 3),
                                                       dtype=np.uint8))
    assert store3.add("ok", nf3, bytes_=nbytes) is True
    assert pres.snapshot()["usado"]["decoded"] == nbytes
    store3.release("ok")
    assert pres.snapshot()["usado"]["decoded"] == 0
    nf4 = NativeResolutionFrame.from_original(np.zeros((100, 100, 3),
                                                       dtype=np.uint8))
    assert store3.add("grande", nf4, bytes_=200000) is False
    assert store3.rechazos >= 1


# ---------------------------------------------------------------------------
# Buffer aditivo, frame_quality y HQ sin reducción destructiva
# ---------------------------------------------------------------------------


def test_buffer_metadatos_aditivos_compatibles():
    buf = StreamRingBuffer()
    buf.push(1, 100.0, b"old", quality=0.1, motion_ratio=0.2)
    f = buf.get(1)
    assert isinstance(f, BufferedFrame)
    assert f.source == "" and f.original_size is None
    assert f.scale_x == 1.0 and f.scale_y == 1.0
    buf.push(2, 105.0, b"new", source="hq", original_size=(2688, 1520),
             analysis_size=(672, 380), crop_origin=(100, 50),
             scale_x=4.0, scale_y=4.0)
    g = buf.get(2)
    assert g.source == "hq"
    assert g.original_size == (2688, 1520)
    assert g.analysis_size == (672, 380)
    assert g.crop_origin == (100.0, 50.0)
    assert (g.scale_x, g.scale_y) == (4.0, 4.0)
    assert g.frame_ts == 105.0


def test_frame_quality_score_native_usa_analisis_sin_tocar_original():
    rng = np.random.default_rng(0)
    original = rng.integers(0, 255, size=(480, 640, 3), dtype=np.uint8)
    copia = original.copy()
    nf = NativeResolutionFrame.from_original(original, analysis_max_side=320)
    assert nf.analysis is not original
    q = fq.FrameQualityScorer().score_native(nf)
    assert isinstance(q, fq.FrameQuality)
    assert np.array_equal(original, copia)  # original no se modifica
    assert original.shape[:2] == (480, 640)


class _FakeCV2:
    IMWRITE_JPEG_QUALITY = 1
    INTER_AREA = 3

    def __init__(self):
        self.resizes = []

    def resize(self, img, size=None, fx=None, fy=None, interpolation=None):
        h, w = img.shape[:2]
        if size is not None:
            nw, nh = size
        else:
            nw, nh = max(1, int(round(w * fx))), max(1, int(round(h * fy)))
        self.resizes.append((w, h, nw, nh))
        return np.zeros((nh, nw, 3), dtype=np.uint8)

    def imencode(self, ext, img, params=None):
        return True, SimpleNamespace(tobytes=lambda: b"jpeg-bytes")


def test_hq_preserva_resolucion_nativa_y_limite_640_solo_sin_flag(monkeypatch):
    frame = np.zeros((1000, 1500, 3), dtype=np.uint8)
    roi = (0.1, 0.1, 0.6, 0.6)  # x 150..900 (750), y 100..600 (500)
    cfg = SimpleNamespace(hq_max_crop_side=640, hq_capture_enabled=True)

    # Con flag ON: NO se reduce el recorte nativo (750×500).
    monkeypatch.setenv("RF_PRESERVE_NATIVE_RESOLUTION", "1")
    assert pf.preserve_native_resolution() is True
    fake = _FakeCV2()
    mgr = HQCaptureManager(on_frame=lambda *a, **k: None, cfg=cfg)
    crop, jpeg = mgr._crop_jpeg(fake, frame, roi)
    assert jpeg == b"jpeg-bytes"
    assert crop.shape[:2] == (500, 750)
    assert fake.resizes == []  # no se llamó a resize destructivo
    assert mgr.stats["native_preserved"] == 1
    assert mgr.snapshot()["preserve_native_resolution"] is True
    assert frame.shape[:2] == (1000, 1500)  # original intacto

    # Con flag OFF: comportamiento histórico (tope 640 en el recorte).
    monkeypatch.setenv("RF_PRESERVE_NATIVE_RESOLUTION", "0")
    assert pf.preserve_native_resolution() is False
    fake2 = _FakeCV2()
    mgr2 = HQCaptureManager(on_frame=lambda *a, **k: None, cfg=cfg)
    crop2, jpeg2 = mgr2._crop_jpeg(fake2, frame, roi)
    assert jpeg2 == b"jpeg-bytes"
    assert fake2.resizes and max(crop2.shape[:2]) <= 640
    assert mgr2.stats["native_preserved"] == 0


def test_flag_preserve_native_resolution_entorno(monkeypatch):
    monkeypatch.delenv("RF_PRESERVE_NATIVE_RESOLUTION", raising=False)
    assert pf.preserve_native_resolution() is False
    monkeypatch.setenv("RF_PRESERVE_NATIVE_RESOLUTION", "1")
    assert pf.preserve_native_resolution() is True
    monkeypatch.setenv("RF_PRESERVE_NATIVE_RESOLUTION", "0")
    assert pf.preserve_native_resolution() is False
