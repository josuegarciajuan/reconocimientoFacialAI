#!/usr/bin/env python3
"""RF V4.10 — AC07: candidato histórico consumido correctamente por el worker.

Bloqueo concreto auditado: el supervisor aceptaba el candidato histórico pero
el worker no encontraba cara ("sin_caras_en_hq", 0 evaluaciones biométricas).
Causa: el candidato `hq_confirm` YA ES el recorte del ROI (`HistoryFrame.jpeg`
= crop), y el worker aplicaba `candidate.roi` (coordenadas del frame ORIGEN)
sobre ese recorte ya recortado, desplazando la región de detección.

Esta prueba es de SENSIBILIDAD: el detector simulado SÓLO devuelve una cara si
se le pasa `roi=None` (recorte completo). Con el defecto (roi=coord origen) no
habría cara; con la corrección la hay.
"""
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker


def _jpeg_bytes():
    import cv2
    img = np.zeros((64, 64, 3), dtype=np.uint8)
    img[16:48, 16:48] = 200
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def _worker(rois_seen, face):
    cfg = Config()
    w = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {},
                               stats=lambda: {}),
        supervisor=SimpleNamespace(complete_with=lambda *a, **k: None),
        buffer_for=lambda c: SimpleNamespace(jpeg=_jpeg_bytes()),
        release=lambda *a: None,
        store=None, cfg=cfg, sink=None, identity=None,
        review_root="/tmp", local_id=1, generation="g1",
        clock=lambda: 100.0)
    import cv2

    def _decode(jpg):
        return cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)

    def _detect(img, camera_id, roi=None, *, zones=True):
        rois_seen.append((roi, zones))
        # Simula la realidad: la cara está en el recorte COMPLETO. Si se limita
        # por el ROI del frame origen (coordenadas que no corresponden al
        # recorte), la región queda fuera y NO se detecta cara.
        if roi is not None:
            return []
        return [face]

    w.decode = _decode
    w._detect = _detect
    w._handle = lambda *a, **k: None
    w._drain_pending = lambda: None
    w._enqueue_presence_publish = lambda *a, **k: None
    w._multiscale_cfg = lambda: {}
    w._pending_extra_regions = lambda *a, **k: []
    w._record_native_sizes = lambda faces: None
    return w


def test_hq_confirm_detecta_sin_roi_origen():
    rois = []
    face = SimpleNamespace(bbox=(20, 20, 44, 44), det_score=0.95,
                           embedding=np.zeros(4, dtype=np.float32),
                           pose=None)
    w = _worker(rois, face)
    cand = FrameCandidate(
        candidate_id="hqhist-1-1", event_id="e1", local_id=1,
        camera_id="15", frame_idx=2_000_001, frame_ts=100.0, bucket_idx=0,
        quality=0.0, motion_ratio=0.0, priority=2,
        reasons=("hq", "hq_confirm"), source="hq_confirm",
        # ROI del frame ORIGEN (NO debe aplicarse al recorte ya recortado).
        roi=(0.55, 0.55, 0.95, 0.95),
        hq_context={"source_kind": "hq_history", "crop_roi": (0.55, 0.55, 0.95, 0.95),
                    "association": {"state": "unique", "method": "scale"}})
    w._process_candidate(cand)
    # La detección se hizo sobre el recorte completo (roi=None) y SIN zonas
    # aprendidas del frame completo -> cara.
    assert rois and all(r is None for r, _z in rois), rois
    assert all(z is False for _r, z in rois), rois
    assert int(getattr(w, "hq_faces", 0)) >= 1


def test_deteccion_ordinaria_conserva_roi():
    """La corrección es específica de hq_confirm; el resto mantiene su ROI."""
    rois = []
    face = SimpleNamespace(bbox=(1, 1, 5, 5), det_score=0.9,
                           embedding=np.zeros(4, dtype=np.float32), pose=None)
    w = _worker(rois, face)
    cand = FrameCandidate(
        candidate_id="c-normal", event_id="e2", local_id=1,
        camera_id="15", frame_idx=10, frame_ts=100.0, bucket_idx=0,
        quality=0.5, motion_ratio=0.1, priority=1,
        reasons=("motion",), source="stream", roi=(0.2, 0.2, 0.6, 0.6))
    w._process_candidate(cand)
    assert rois and rois[0][0] == (0.2, 0.2, 0.6, 0.6)
    assert rois[0][1] is True  # la ruta ordinaria conserva las zonas


def test_hq_crop_fallback_pasada_alta_si_baja_vacia():
    """AC07/AC11: recorte HQ sin cara en 640 -> intenta 1280 antes de vacío."""
    cfg = Config()
    w = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {}, stats=lambda: {}),
        supervisor=SimpleNamespace(complete_with=lambda *a, **k: None),
        buffer_for=lambda c: SimpleNamespace(jpeg=_jpeg_bytes()),
        release=lambda *a: None, store=None, cfg=cfg, sink=None, identity=None,
        review_root="/tmp", local_id=1, generation="g1", clock=lambda: 100.0)
    face = SimpleNamespace(bbox=(10, 10, 40, 40), det_score=0.9,
                           embedding=np.zeros(4, dtype=np.float32), pose=None)
    low, high = [], []
    w.analyze_low = lambda img: (low.append(1) or [])
    w.analyze_high = lambda img: (high.append(1) or [face])
    img = np.zeros((64, 64, 3), dtype=np.uint8)
    faces = w._detect(img, "1", zones=False)
    assert len(low) == 1 and len(high) == 1
    assert faces and faces[0] is face


def test_sesion_con_hq_pendiente_no_se_cierra_por_pista_vencida():
    """AC08/AC11: la pista/sesión se conserva mientras el pase HQ está pendiente."""
    face = SimpleNamespace(bbox=(20, 20, 44, 44), det_score=0.95,
                           embedding=np.zeros(4, dtype=np.float32), pose=None)
    w = _worker([], face)
    tid = w._track_for("15", (20, 20, 44, 44), 1, ts=100.0)
    clave = f"1:15:{tid}"
    # Sin HQ pendiente, una pista vencida se cierra y se crea otra.
    tid2 = w._track_for("15", (20, 20, 44, 44), 999, ts=1000.0)
    assert tid2 != tid
    # Con HQ pendiente, la pista vencida se conserva hasta consumir/vencer.
    w._track_for("15", (20, 20, 44, 44), 1, ts=100.0)
    clave2 = f"1:15:{w._tracks['15'][-1][0]}"
    w._hq_pending_session_set(clave2)
    assert w._hq_pending_session_active(clave2) is True
    tid3 = w._track_for("15", (20, 20, 44, 44), 999, ts=2000.0)
    assert f"1:15:{tid3}" == clave2
    w._hq_pending_session_clear(clave2)
    assert w._hq_pending_session_active(clave2) is False
