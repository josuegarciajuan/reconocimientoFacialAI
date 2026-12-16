"""Captura HQ RTSP main con pool caliente (spec 50, Fase 2)."""
from __future__ import annotations

import time
from types import SimpleNamespace

import cv2
import numpy as np

from motor.core.config import Config
from motor.core.hq_capture import HQCaptureManager, is_main, main_url


class _FakeCapture:
    def __init__(self):
        self.stopped = False
        self.img = np.full((480, 640, 3), 120, dtype=np.uint8)

    def read_latest(self, timeout=0.2):
        return True, self.img, time.time(), 0

    def stop(self):
        self.stopped = True


def _cfg(**kw):
    c = Config()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_main_url_cambia_subtype_y_detecta():
    sub = "rtsp://u:p@1.2.3.4:556/cam/realmonitor?channel=14&subtype=1"
    main = main_url(sub)
    assert "subtype=0" in main
    assert is_main(main) and not is_main(sub)
    assert main_url("rtsp://u:p@h/cam?channel=1").endswith("subtype=0")


def test_sesion_entrega_recorte_ampliado_y_cierra():
    frames = []
    cfg = _cfg(hq_max_concurrent=1, hq_window_s=0.05, hq_keepalive_s=0.15,
               hq_cooldown_s=0.0, hq_fps=20.0)
    mgr = HQCaptureManager(
        on_frame=lambda cam, loc, ts, jpeg, roi: frames.append((cam, jpeg, roi)),
        cfg=cfg, opener=lambda url: _FakeCapture())
    try:
        r = mgr.request("40", 3, "rtsp://u:p@h/cam?channel=14&subtype=1",
                        roi=(0.25, 0.25, 0.75, 0.75))
        assert r == "started"
        deadline = time.time() + 1.5
        while time.time() < deadline and len(frames) < 3:
            time.sleep(0.02)
        assert len(frames) >= 1
        cam, jpeg, roi = frames[0]
        assert cam == "40" and jpeg[:2] == b"\xff\xd8"
        # el recorte debe ser más pequeño que el frame (320x240)
        img = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert img.shape[0] == 240 and img.shape[1] == 320
        # al vencer la ventana + keepalive la sesión se cierra
        fin = time.time() + 3.0
        while time.time() < fin and mgr.is_active("40"):
            time.sleep(0.05)
        assert not mgr.is_active("40")
    finally:
        mgr.stop()


def test_presupuesto_y_cooldown():
    frames = []
    cfg = _cfg(hq_max_concurrent=1, hq_window_s=0.2, hq_keepalive_s=0.5,
               hq_cooldown_s=5.0, hq_fps=10.0)
    mgr = HQCaptureManager(
        on_frame=lambda *a: frames.append(a), cfg=cfg,
        opener=lambda url: _FakeCapture())
    try:
        assert mgr.request("40", 3, "rtsp://h/cam?subtype=1") in ("started",)
        # misma cámara -> activa; otra cámara con presupuesto lleno -> budget
        assert mgr.request("40", 3, "rtsp://h/cam?subtype=1") == "active"
        assert mgr.request("41", 3, "rtsp://h/cam?subtype=1") == "budget"
    finally:
        mgr.stop()


def test_desactivado_y_paused_no_arrancan():
    cfg = _cfg(hq_capture_enabled=False)
    mgr = HQCaptureManager(on_frame=lambda *a: None, cfg=cfg,
                           opener=lambda url: _FakeCapture())
    assert mgr.request("40", 3, "rtsp://h/cam") == "disabled"
    cfg2 = _cfg()
    mgr2 = HQCaptureManager(on_frame=lambda *a: None, cfg=cfg2,
                            opener=lambda url: _FakeCapture(),
                            paused=lambda: True)
    assert mgr2.request("40", 3, "rtsp://h/cam") == "paused"
    assert mgr2.request("40", 3, "") == "no_url"
