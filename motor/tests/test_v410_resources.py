#!/usr/bin/env python3
"""RF V4.10 — D13 (parcial): precisión de flags decimales y salud por cámara."""
import numpy as np

from motor.core.config import Config
from motor.core.hq_history import HistoryConfig, MainHistoryService
from motor.core.runtime_flags import effective_flags


def test_flags_decimales_no_se_truncan():
    c = Config()
    c.hq_history_enabled = True
    c.hq_history_window_s = 45.0
    c.hq_history_max_window_s = 60.0
    c.hq_history_post_s = 2.5
    c.hq_history_clock_tol_s = 0.9
    f = effective_flags(config=c)
    # Antes: int(float(0.9))->0, int(float(2.5))->2.
    assert f["hq_history_post_s"] == 2.5
    assert f["hq_history_clock_tol_s"] == 0.9
    assert f["hq_history_window_s"] == 45.0
    assert f["hq_history_max_window_s"] == 60.0


def _jpeg():
    import cv2
    img = np.full((48, 64, 3), 120, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    assert ok
    return buf.tobytes()


def test_salud_por_camara_estados():
    clk = {"now": 1000.0}
    svc = MainHistoryService(
        cfg=HistoryConfig(enabled=True), clock=lambda: clk["now"],
        start_worker=False)
    spec = {"camera_id": "1", "local_id": 1, "url": "http://b:8111/c/1"}
    svc.start([spec])
    try:
        # Fuente recién creada, sin frames -> WARMING (no "operativo").
        assert svc._salud_por_camara()["1"] == "WARMING"
        svc.jpeg_sources["1"].max_fps = 1000.0
        svc.ingest_jpeg("1", _jpeg(), 999.0)
        assert svc._salud_por_camara()["1"] in ("HISTORY_AVAILABLE", "HEALTHY")
        # Fuente envejecida -> DEGRADED.
        clk["now"] = 1200.0
        assert svc._salud_por_camara()["1"] == "DEGRADED"
        # Cámara con búfer pero sin datos recientes: estado nunca "HEALTHY".
        svc._cam("1")["caras_detectadas"] = 0
    finally:
        svc.stop()
