"""RF V4.2/Q03 — política global de substream, HQ bajo demanda y estabilidad."""
from __future__ import annotations

import numpy as np
import pytest

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.hq_capture import (
    HQCaptureManager,
    bbox_a_principal,
    is_main,
    main_url,
    motion_substream_enabled,
    roi_normalizada_a_px,
    substream_url,
)
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_camera_worker import CameraWorker
from motor.stream_runner import CameraSpec, StreamRunner


def test_substream_url_formatos():
    sub = "rtsp://u:p@1.2.3.4:554/cam/realmonitor?channel=1&subtype=0"
    assert substream_url(sub) == (
        "rtsp://u:p@1.2.3.4:554/cam/realmonitor?channel=1&subtype=1", "")
    # Ya es substream: no cambia.
    sub1 = sub.replace("subtype=0", "subtype=1")
    assert substream_url(sub1)[0] == sub1
    # Formato chID/streamType.
    ch = "rtsp://u:p@80.28.208.122:557/chID=1&streamType=sub"
    assert substream_url(ch)[0] == ch
    chm = "rtsp://u:p@80.28.208.122:557/chID=1&streamType=main"
    assert substream_url(chm)[0] == ch.replace("streamType=main", "streamType=sub")
    # Sin forma identificable: misma URL + motivo de degradación.
    raro = "rtsp://u:p@host/stream"
    url, motivo = substream_url(raro)
    assert url == raro and motivo == "sin_substream_identificable"


def test_main_url_y_is_main_ambos_formatos():
    sub = "rtsp://u:p@h/cam/realmonitor?channel=2&subtype=1"
    main = main_url(sub)
    assert main.endswith("subtype=0") and is_main(main) and not is_main(sub)
    ch = "rtsp://u:p@h:557/chID=3&streamType=sub"
    chm = main_url(ch)
    assert chm.endswith("streamType=main") and is_main(chm) and not is_main(ch)


def test_politica_substream_en_spec(tmp_path):
    url_main = "rtsp://u:p@172.16.51.219:554/cam/realmonitor?channel=1&subtype=0"
    spec = CameraSpec(local_id=1, camera_id="14", url=url_main)
    out = StreamRunner._spec_con_substream(spec)
    assert out.url.endswith("subtype=1")
    assert out.stream_profile() == {"channel": "1", "subtype": "1"}
    assert "stream_motion_note" not in out.public()
    # Hotel ya en substream: no se toca.
    hotel = CameraSpec(local_id=3, camera_id="35",
                       url="rtsp://u:p@h:556/cam/realmonitor?channel=1&subtype=1")
    assert StreamRunner._spec_con_substream(hotel).url == hotel.url
    # URL sin substream identificable: degradación registrada, misma URL.
    raro = CameraSpec(local_id=3, camera_id="99", url="rtsp://u:p@h/stream")
    out2 = StreamRunner._spec_con_substream(raro)
    assert out2.url == raro.url
    assert out2.public()["stream_motion_note"] == "sin_substream_identificable"


def test_flag_motion_substream_entorno(monkeypatch):
    monkeypatch.delenv("RF_STREAM_MOTION_SUBSTREAM", raising=False)
    assert motion_substream_enabled() is False
    monkeypatch.setenv("RF_STREAM_MOTION_SUBSTREAM", "1")
    assert motion_substream_enabled() is True


def test_conversion_bbox_substream_a_principal_error_menor_1px():
    bbox = (100, 50, 300, 200)
    for main_wh in ((1920, 1080), (2688, 1520)):
        got = bbox_a_principal(bbox, (704, 576), main_wh)
        expected = (
            bbox[0] * main_wh[0] / 704, bbox[1] * main_wh[1] / 576,
            bbox[2] * main_wh[0] / 704, bbox[3] * main_wh[1] / 576,
        )
        for a, b in zip(got, expected):
            assert abs(a - b) <= 1.0
    # ROI normalizada: misma caja expresada en px en sub y en main.
    roi = (100 / 704, 50 / 576, 300 / 704, 200 / 576)
    p_sub = roi_normalizada_a_px(roi, 704, 576)
    p_main = roi_normalizada_a_px(roi, 1920, 1080)
    conv = bbox_a_principal(p_sub, (704, 576), (1920, 1080))
    for a, b in zip(conv, p_main):
        assert abs(a - b) <= 1


class _GovBloquea:
    def permite_prioridad(self, prioridad):
        return False


class _Cfg:
    hq_capture_enabled = True
    hq_max_concurrent = 2
    hq_keepalive_s = 5.0
    hq_window_s = 1.0
    hq_cooldown_s = 0.0
    hq_fps = 4.0
    hq_open_timeout_ms = 1000


def test_hq_bypass_governor_solo_con_flag():
    mgr = HQCaptureManager(
        on_frame=lambda *a, **k: None, cfg=_Cfg(), opener=lambda url: None,
        paused=lambda: False, governor=_GovBloquea())
    url = "rtsp://u:p@h/cam/realmonitor?channel=1&subtype=0"
    assert mgr.request("14", 1, url) == "governor"
    r = mgr.request("14", 1, url, bypass_governor=True)
    assert r != "governor"
    try:
        mgr.stop()
    except Exception:
        pass


def test_token_bucket_hq_primer_candidato():
    sr = StreamRunner(specs=[], mode="shadow")
    sr._hq_first_rate = 1.0
    sr._hq_first_burst = 2.0
    sr._hq_first_tokens = 2.0
    sr._hq_first_last = 100.0
    assert sr._hq_first_token(now=100.0) is True
    assert sr._hq_first_token(now=100.0) is True
    assert sr._hq_first_token(now=100.0) is False  # agotado
    assert sr._hq_first_token(now=101.0) is True   # recarga 1 token/s


class _Motion:
    def __init__(self):
        self.calls = 0

    def process(self, frame):
        self.calls += 1
        return (0, False)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _worker(clock):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = _Motion()
    w = CameraWorker(
        local_id=1, camera_id="17", buffer=buf, selector=sel,
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=motion, encoder=lambda f: b"j",
        resize=lambda f: f, quality_fn=lambda f: 0.0, clock=clock)
    return w, motion


def test_fotograma_corrupto_no_alimenta_movimiento():
    clock = Clock()
    w, motion = _worker(clock)
    w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8), ts=1000.0, corrupt=True)
    assert motion.calls == 0
    assert w.motion_suppressed_frames == 1
    w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8), ts=1000.1)
    assert motion.calls == 1


class _CapMudo:
    """Captura que no entrega frames (substream inutilizable)."""
    reconnects = 0
    dropped = 0
    last_error = ""
    last_frame_ts = 0.0

    def stats(self):
        return {"frames_read": 0, "open_failures": 2, "state": "stopped",
                "decode_errors": 0, "reconnects": 0}

    def read_latest(self, timeout=0.0):
        return (False, None, 0.0, 0)

    def stop(self):
        pass


class _CapBuena:
    reconnects = 0
    dropped = 0
    last_error = ""
    last_frame_ts = 0.0
    _done = False

    def stats(self):
        return {"frames_read": 1, "open_failures": 0, "state": "streaming",
                "decode_errors": 0, "reconnects": 0}

    def read_latest(self, timeout=0.0):
        if self._done:
            return (False, None, 0.0, 0)
        self._done = True
        return (True, np.zeros((8, 8, 3), dtype=np.uint8), 1000.0, 0)

    def stop(self):
        pass


def test_fallback_por_fuente_si_substream_no_entrega():
    import time as _time
    calls = []
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = _Motion()

    def factory(url, om, rm):
        calls.append(url)
        return _CapMudo() if len(calls) == 1 else _CapBuena()

    w = CameraWorker(
        local_id=1, camera_id="19", url="rtsp://u:p@h/cam?channel=1&subtype=1",
        buffer=buf, selector=sel, on_candidate=lambda c: None,
        on_event_closed=lambda e: None, motion_detector=motion,
        encoder=lambda f: b"j", resize=lambda f: f, quality_fn=lambda f: 0.0,
        capture_factory=factory,
        fallback_url="rtsp://u:p@h/cam?channel=1&subtype=0")
    w.substream_fallback_s = 0.02
    w.run(max_frames=1, stop=lambda: False)
    assert len(calls) == 2
    assert calls[1].endswith("subtype=0")
    assert w.fallback_active is True
    assert "fallback_main" in w.stream_motion_note
    assert w.frames >= 1


class _CapAncha:
    """Substream que devuelve resolución de main (no reduce): 1920 px."""
    reconnects = 0
    dropped = 0
    last_error = ""
    last_frame_ts = 0.0

    def stats(self):
        return {"frames_read": 5, "open_failures": 0, "state": "streaming",
                "width": 1920, "height": 1080, "decode_errors": 0,
                "reconnects": 0}

    def read_latest(self, timeout=0.0):
        return (False, None, 0.0, 0)

    def stop(self):
        pass


def test_fallback_si_substream_no_reduce_resolucion():
    calls = []
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = _Motion()

    def factory(url, om, rm):
        calls.append(url)
        return _CapAncha() if len(calls) == 1 else _CapBuena()

    w = CameraWorker(
        local_id=1, camera_id="14", url="rtsp://u:p@h/cam?channel=1&subtype=1",
        buffer=buf, selector=sel, on_candidate=lambda c: None,
        on_event_closed=lambda e: None, motion_detector=motion,
        encoder=lambda f: b"j", resize=lambda f: f, quality_fn=lambda f: 0.0,
        capture_factory=factory,
        fallback_url="rtsp://u:p@h/cam?channel=1&subtype=0")
    w.run(max_frames=1, stop=lambda: False)
    assert len(calls) == 2
    assert calls[1].endswith("subtype=0")
    assert "sin_reduccion" in w.stream_motion_note


def test_motion_dontcare_escala_con_resolucion_substream():
    from types import SimpleNamespace
    clock = Clock()
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    sel = CandidateSelector(SelectorConfig(bucket_ms=500))
    motion = _Motion()
    motion.cfg = SimpleNamespace(dontCare=120)
    w = CameraWorker(
        local_id=1, camera_id="15", buffer=buf, selector=sel,
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=motion, encoder=lambda f: b"j",
        resize=lambda f: f, quality_fn=lambda f: 0.0, clock=clock,
        motion_rescale_ref=(960, 540))
    # Frame redimensionado 352x288 (704x576 con resize 0.5): ratio ~0.196.
    w.process_frame(np.zeros((288, 352, 3), dtype=np.uint8), ts=1000.0)
    assert motion.calls == 1
    assert 20 <= motion.cfg.dontCare <= 25


def test_buffer_concurrente_sin_keyerror():
    import threading as _th
    buf = StreamRingBuffer(max_seconds=1.0, max_bytes=5000)
    errors = []

    def escritor(base):
        try:
            for i in range(2000):
                idx = base + i
                buf.push(idx, 1000.0 + i * 0.001, b"x" * 50)
                buf.pin(idx)
                buf.unpin(idx)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    hilos = [_th.Thread(target=escritor, args=(k * 100000,)) for k in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert errors == []
    assert buf.stats()["frames"] >= 0


def test_hq_fps_respeta_entorno_systemd(monkeypatch, tmp_path):
    from motor.core.config import Config
    monkeypatch.setenv("RF_HQ_FPS", "1")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.hq_fps == 1.0


def test_estabilizacion_tras_error_o_reconexion():
    clock = Clock()
    w, motion = _worker(clock)
    w.motion_stabilize_s = 2.0
    w._note_capture_health({"decode_errors": 1, "reconnects": 0}, ts=1000.0)
    assert w._motion_suppress_until == pytest.approx(1002.0)
    for ts in (1000.5, 1001.9):
        w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8), ts=ts)
    assert motion.calls == 0
    w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8), ts=1002.5)
    assert motion.calls == 1
    # Reconexión también arma la ventana.
    w._note_capture_health({"decode_errors": 1, "reconnects": 1}, ts=1010.0)
    assert w._motion_suppress_until == pytest.approx(1012.0)
    w.process_frame(np.zeros((8, 8, 3), dtype=np.uint8), ts=1011.0)
    assert motion.calls == 1
