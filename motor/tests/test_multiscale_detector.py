"""Tests V3/F7 — detección multiescala, escalonada y mosaicos solapados."""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from motor.core.face_body_association import Region
from motor.core.multiscale_detector import (
    MultiscaleConfig, StagedMultiscalePipeline, coverage_by_face_size,
    generate_tiles, map_face_to_original, merge_detections,
    multiscale_enabled, preprocess_adaptive, prioritize_tiles,
    run_tiled_detection)
from motor.stream_inference_worker import InferenceWorker


@dataclasses.dataclass
class FakeFace:
    bbox: tuple
    det_score: float = 0.9
    kps: object = None
    landmarks: object = None


def _img(w=640, h=480, bg=20):
    return np.full((h, w, 3), int(bg), dtype=np.uint8)


def _rect(img, x, y, w, h, val=255):
    img[y:y + h, x:x + w] = int(val)
    return img


def _contour_detector(min_rel_side=0.0, det_size=640, calls=None):
    """Detector sintético: cada rectángulo blanco es una 'cara'.

    Emula la pérdida de caras pequeñas del detector real: solo ve formas cuyo
    lado relativo al lado mayor de la entrada >= ``min_rel_side``. No depende
    de píxeles reales de personas (escenas geométricas).
    """
    def _detect(img):
        arr = np.asarray(img)
        if calls is not None:
            calls.append(arr.shape[:2])
        if arr.ndim < 2 or arr.size == 0:
            return []
        if arr.ndim == 3:
            gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        else:
            gray = arr
        _, mask = cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY)
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
        h_in, w_in = arr.shape[:2]
        ref = float(max(h_in, w_in, 1))
        out = []
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if w < 4 or h < 4:
                continue
            if max(w, h) / ref < float(min_rel_side):
                continue
            out.append(FakeFace(
                bbox=(int(x), int(y), int(x + w), int(y + h)),
                det_score=float(min(0.99, 0.5 + (w * h) / 20000.0))))
        return out
    return _detect


# ---------------------------------------------------------------- flag/config

def test_flag_off_por_defecto_y_config_desde_entorno(monkeypatch):
    monkeypatch.delenv("RF_MULTISCALE_DETECT", raising=False)
    assert multiscale_enabled() is False
    cfg = MultiscaleConfig.desde_entorno()
    assert cfg.enabled is False
    assert cfg.overlap == pytest.approx(0.20)
    assert cfg.max_tiles == 4 and cfg.tile_rows == 2 and cfg.tile_cols == 2
    assert cfg.etapas() == ("economic", "motion", "body",
                            "multiscale", "adaptive")

    monkeypatch.setenv("RF_MULTISCALE_DETECT", "1")
    monkeypatch.setenv("RF_MULTISCALE_OVERLAP", "0.25")
    monkeypatch.setenv("RF_MULTISCALE_MAX_TILES", "2")
    monkeypatch.setenv("RF_MULTISCALE_STAGES", "economic,body,adaptive")
    assert multiscale_enabled() is True
    cfg2 = MultiscaleConfig.desde_entorno()
    assert cfg2.enabled is True
    assert cfg2.overlap == pytest.approx(0.25)
    assert cfg2.max_tiles == 2
    assert cfg2.etapas() == ("economic", "body", "adaptive")


# ---------------------------------------------------------------- mosaicos

def test_mosaicos_solapados_20_por_ciento_cubren_toda_la_imagen():
    tiles = generate_tiles(1000, 500, rows=2, cols=2, overlap=0.20)
    assert len(tiles) == 4
    assert min(t.x1 for t in tiles) == 0
    assert max(t.x2 for t in tiles) == 1000
    assert min(t.y1 for t in tiles) == 0
    assert max(t.y2 for t in tiles) == 500
    # Filas 2x2: solapamiento horizontal ~20 % del ancho del mosaico.
    fila = [t for t in tiles if t.row == 0]
    fila.sort(key=lambda t: t.col)
    solape = fila[0].x2 - fila[1].x1
    assert solape / fila[0].width == pytest.approx(0.20, abs=0.01)
    assert generate_tiles(0, 100) == []


def test_prioriza_mosaicos_de_regiones_no_resueltas_y_limita_presupuesto():
    cfg = MultiscaleConfig(enabled=True, tile_rows=2, tile_cols=2,
                           overlap=0.20, max_tiles=1, tile_trigger_px=100,
                           priority_extra=4)
    tiles = generate_tiles(800, 600, rows=2, cols=2, overlap=0.20)
    ordered = prioritize_tiles(tiles, [(0.75, 0.75, 0.95, 0.95)], 800, 600)
    assert (ordered[0].row, ordered[0].col) == (1, 1)

    calls = []
    det = _contour_detector(calls=calls)
    img = _img(800, 600)
    faces, used, n_calls, dups = run_tiled_detection(
        img, det, cfg, unresolved_boxes=[(0.75, 0.75, 0.95, 0.95)])
    assert used == 1 and n_calls == 1 and len(calls) == 1
    assert faces == [] and dups == 0

    # Presupuesto F2 denegado: no se lanza ningún mosaico.
    seen_priorities = []
    faces2, used2, n2, _ = run_tiled_detection(
        img, det, cfg, budget=lambda p: seen_priorities.append(p) or False)
    assert used2 == 0 and n2 == 0 and faces2 == []
    assert seen_priorities == [4]


def test_rostro_en_limite_de_mosaico_se_mapea_y_no_se_duplica():
    img = _img(400, 200)
    # La cara cruza el límite entre los dos mosaicos (x ~ 190..230).
    _rect(img, 190, 50, 40, 40)
    calls = []
    det = _contour_detector(calls=calls)
    cfg = MultiscaleConfig(enabled=True, tile_rows=1, tile_cols=2,
                           overlap=0.20, max_tiles=2, tile_trigger_px=100)
    faces, used, n_calls, dups = run_tiled_detection(img, det, cfg)
    assert used == 2 and n_calls == 2
    assert len(faces) == 1, "el solapamiento no debe duplicar la cara"
    x1, y1, x2, y2 = faces[0].bbox
    assert abs(x1 - 190) <= 2 and abs(x2 - 230) <= 2
    assert abs(y1 - 50) <= 2 and abs(y2 - 90) <= 2
    # El mosaico derecho (que contiene la cara completa) tiene mejor score.
    assert faces[0].det_score > 0.57


def test_merge_duplicados_por_iou_y_correspondencia():
    a = FakeFace((100, 100, 120, 120), 0.7)
    dup_iou = FakeFace((102, 101, 121, 120), 0.9)
    # Mismo centro aprox. y tamaño distinto (correspondencia sin IoU alto).
    b = FakeFace((100, 100, 120, 120), 0.6)
    dup_corr = FakeFace((104, 104, 130, 130), 0.8)
    lejos = FakeFace((300, 300, 320, 320), 0.95)
    out = merge_detections([a, dup_iou, b, dup_corr, lejos],
                           iou_threshold=0.35, center_ratio=0.35)
    assert len(out) == 2
    assert out[0].det_score == pytest.approx(0.9)  # conserva la mejor
    assert out[1].bbox == (300, 300, 320, 320)


def test_map_face_a_coordenadas_originales_y_kps():
    f = FakeFace((20, 10, 60, 50), 0.8,
                 kps=np.array([[30, 20], [50, 30]], dtype=np.float32))
    mapped = map_face_to_original(f, 100, 200, factor=2.0)
    assert mapped.bbox == (110, 205, 130, 225)
    assert mapped.kps[0, 0] == pytest.approx(115.0)
    assert mapped.kps[0, 1] == pytest.approx(210.0)


# ---------------------------------------------------------------- etapas / asociación

def test_cara_grande_y_dos_pequenas_cobertura_por_tamano():
    img = _img(960, 540)
    _rect(img, 300, 100, 120, 120)    # grande
    _rect(img, 90, 300, 20, 20)       # pequeña 1
    _rect(img, 700, 400, 24, 24)      # pequeña 2
    gt = [{"bbox": (300, 100, 420, 220)},
          {"bbox": (90, 300, 110, 320)},
          {"bbox": (700, 400, 724, 424)}]
    det = _contour_detector(min_rel_side=0.03)
    inicial = det(img)
    # La pasada económica (frame completo) solo ve la cara grande.
    assert len(inicial) == 1 and inicial[0].bbox[2] - inicial[0].bbox[0] >= 100
    cfg = MultiscaleConfig(
        enabled=True, tile_rows=2, tile_cols=2, overlap=0.20,
        max_tiles=4, tile_trigger_px=400, small_px=80)
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=inicial, regions=[])
    assert len(res.faces) == 3
    assert "multiscale" in res.stages_run
    assert res.tiles_used >= 1
    cov = coverage_by_face_size(res.faces, gt, thresholds=(32, 64, 128))
    assert cov["<=32"]["total"] == 2 and cov["<=32"]["covered"] == 2
    assert cov["64-128"]["total"] == 1 and cov["<=32"]["pct"] == 100.0


def test_deteccion_inicial_no_impide_recuperar_otra_persona():
    img = _img(480, 360)
    _rect(img, 60, 80, 50, 50)      # persona 1 (ya detectada)
    _rect(img, 320, 150, 50, 50)    # persona 2 (región sin cara)
    face1 = FakeFace((60, 80, 110, 130), 0.9)
    regs = [
        Region(bbox=(40 / 480, 50 / 360, 140 / 480, 180 / 360),
               kind="body", track_key="p1"),
        Region(bbox=(290 / 480, 120 / 360, 400 / 480, 240 / 360),
               kind="body", track_key="p2"),
    ]
    det = _contour_detector(min_rel_side=0.02)
    cfg = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=[face1], regions=regs)
    assert len(res.faces) == 2
    assert res.unresolved_before and not res.unresolved_after
    assert "body" in res.stages_run
    # Se detiene al resolver todas las regiones: no gasta multiescala/adaptativo.
    assert "multiscale" in res.stages_skipped
    assert "adaptive" in res.stages_skipped


def test_tres_personas_proximas_y_cruce_sin_duplicados():
    img = _img(640, 480)
    _rect(img, 200, 150, 40, 50)
    _rect(img, 245, 150, 40, 50)
    _rect(img, 290, 150, 40, 50)
    regs = [
        Region(bbox=(180 / 640, 120 / 480, 270 / 640, 230 / 480),
               kind="body", track_key="p1"),
        Region(bbox=(215 / 640, 120 / 480, 305 / 640, 230 / 480),
               kind="body", track_key="p2"),
        Region(bbox=(250 / 640, 120 / 480, 340 / 640, 230 / 480),
               kind="body", track_key="p3"),
    ]
    inicial = [FakeFace((245, 150, 285, 200), 0.9)]
    det = _contour_detector(min_rel_side=0.02)
    cfg = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=inicial, regions=regs)
    assert len(res.faces) == 3
    # Sin duplicados de las regiones solapadas.
    for i in range(len(res.faces)):
        for j in range(i + 1, len(res.faces)):
            assert merge_detections([res.faces[i], res.faces[j]]) \
                and len(merge_detections([res.faces[i], res.faces[j]])) == 2
    assert not res.unresolved_after


def test_preprocesado_adaptativo_recupera_rostro_parcial_y_respeta_presupuesto():
    # Imagen de bajo contraste; el "detector" solo ve la cara cuando el recorte
    # tiene contraste suficiente (CLAHE).
    img = np.tile(np.linspace(35, 85, 200, dtype=np.uint8), (200, 1))
    img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    img[60:100, 60:100] = 110
    raw = img[40:140, 40:140]
    prep = preprocess_adaptive(raw, "clahe")
    umbral = (float(raw.std()) + float(prep.std())) / 2.0
    assert float(raw.std()) < umbral < float(prep.std())

    def _det_contraste(im):
        if float(np.asarray(im).std()) <= umbral:
            return []
        return [FakeFace((20, 20, 60, 60), 0.8)]

    region = Region(bbox=(0.2, 0.2, 0.7, 0.7), kind="body", track_key="p")
    cfg = MultiscaleConfig(
        enabled=True, small_px=80, tile_trigger_px=9999,
        stages=("motion", "body", "multiscale", "adaptive"),
        region_upscale=2.0, adaptive_mode="clahe")
    pipe = StagedMultiscalePipeline(_det_contraste, cfg)
    res = pipe.run(img, initial_faces=[], regions=[region])
    assert res.adaptive_used is True
    assert "adaptive" in res.stages_run
    assert len(res.faces) == 1
    assert res.unresolved_after == []

    # Sin presupuesto para la etapa adaptativa (prioridad 5): no se ejecuta.
    cfg2 = dataclasses.replace(cfg, stages=("body", "multiscale", "adaptive"))
    res2 = StagedMultiscalePipeline(
        _det_contraste, cfg2, budget=lambda p: p < 5).run(
            img, initial_faces=[], regions=[region])
    assert res2.adaptive_used is False
    assert "adaptive" in res2.stages_skipped
    assert res2.faces == []


def test_falsos_positivos_no_aumentan_frente_a_linea_base():
    img = _img(800, 500)
    _rect(img, 200, 100, 100, 100)     # cara grande real
    _rect(img, 100, 350, 22, 22)       # cara pequeña real
    _rect(img, 650, 350, 22, 22)       # cara pequeña real
    _rect(img, 400, 250, 30, 30)       # falso positivo facial (no GT)
    gt = [{"bbox": (200, 100, 300, 200)},
          {"bbox": (100, 350, 122, 372)},
          {"bbox": (650, 350, 672, 372)}]
    det = _contour_detector(min_rel_side=0.03)
    baseline = _contour_detector(min_rel_side=0.03)(img)

    def _iou_t(a, b):
        ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
        ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        aa = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
        ab = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
        return inter / (aa + ab - inter) if aa + ab - inter > 0 else 0.0

    def _falsos(faces):
        fp = 0
        for f in faces:
            if not any(_iou_t(f.bbox, g["bbox"]) >= 0.5 for g in gt):
                fp += 1
        return fp

    fp_base = _falsos(baseline)
    cfg = MultiscaleConfig(
        enabled=True, tile_rows=2, tile_cols=2, overlap=0.20,
        max_tiles=4, tile_trigger_px=400, small_px=80)
    res = StagedMultiscalePipeline(det, cfg).run(
        img, initial_faces=baseline, regions=[])
    fp_final = _falsos(res.faces)
    cov_base = coverage_by_face_size(baseline, gt, thresholds=(32, 64, 128))
    cov_final = coverage_by_face_size(res.faces, gt, thresholds=(32, 64, 128))
    assert fp_final <= fp_base * 1.10
    assert fp_final == fp_base == 1
    assert cov_final["<=32"]["covered"] == 2
    assert cov_base["<=32"]["covered"] == 0
    assert cov_final["<=32"]["pct"] > cov_base["<=32"]["pct"]


# ---------------------------------------------------------------- integración worker

def _worker_con(cfg_ms):
    w = InferenceWorker.__new__(InferenceWorker)
    w.multiscale_config = cfg_ms
    w.multiscale_budget_ok = None
    w.resource_governor = None
    for a in ("multiscale_detected", "multiscale_regions",
              "multiscale_tiles", "multiscale_adaptive",
              "multiscale_duplicates", "multiscale_calls",
              "body_redetected"):
        setattr(w, a, 0)
    return w


def test_worker_f7_recupera_segunda_region_y_off_no_cambia():
    img = _img(480, 360)
    _rect(img, 60, 80, 50, 50)
    _rect(img, 320, 150, 50, 50)
    cand = SimpleNamespace(
        body_tracks=({"track_key": "p1", "bbox": [40 / 480, 50 / 360, 140 / 480, 180 / 360]},
                     {"track_key": "p2", "bbox": [290 / 480, 120 / 360, 400 / 480, 240 / 360]}),
        roi=None)
    llamadas = []

    def _analyze_low(im):
        llamadas.append(im.shape[:2])
        return _contour_detector(min_rel_side=0.02)(im)

    cfg_on = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)
    w = _worker_con(cfg_on)
    w.analyze_low = _analyze_low
    face1 = FakeFace((60, 80, 110, 130), 0.9)
    out = w._detect_multiscale_staged(img, cand, [face1])
    assert len(out) == 2
    assert w.multiscale_detected == 1
    assert w.multiscale_regions >= 1
    assert w.body_redetected == 0

    # Flag OFF: devuelve las caras iniciales sin llamar al detector ni tocar nada.
    calls_off = []
    w_off = _worker_con(MultiscaleConfig(enabled=False))
    w_off.analyze_low = lambda im: calls_off.append(1) or []
    assert w_off._detect_multiscale_staged(img, cand, [face1]) == [face1]
    assert calls_off == []


def test_worker_f7_respeta_presupuesto_gobernador():
    img = _img(400, 300)
    _rect(img, 100, 100, 40, 40)
    cand = SimpleNamespace(
        body_tracks=({"track_key": "p1", "bbox": [0.2, 0.25, 0.45, 0.6]},),
        roi=None)
    cfg_on = MultiscaleConfig(enabled=True, small_px=10, tile_trigger_px=9999)
    w = _worker_con(cfg_on)
    w.analyze_low = lambda im: [FakeFace((30, 30, 60, 60), 0.8)]
    gov = SimpleNamespace(permite_prioridad=lambda p: False)
    w.resource_governor = gov
    out = w._detect_multiscale_staged(img, cand, [])
    assert out == []
    assert w.multiscale_calls == 0
