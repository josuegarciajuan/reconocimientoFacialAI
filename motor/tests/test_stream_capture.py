"""Tests del capturador RTSP de última-foto — motor/tests/test_stream_capture.py.

Sin cámara ni red: un opener falso entrega frames a ritmo controlado y el test
avanza la máquina de estados con `_step()` de forma determinista. Se cubren:
quedarse con el último frame, contador de descartes, reconexión tras fallo,
backoff exponencial y su interrupción con `stop()`, y la integración con el
worker/runner.
"""
from __future__ import annotations

import time

import pytest

from motor.core.stream_capture import LatestFrameCapture


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


class FakeCap:
    """Captura falsa con una secuencia fija de resultados ``(ok, frame)``."""

    def __init__(self, results=None, opened: bool = True):
        self.results = list(results or [])
        self.opened = opened
        self.released = False

    def isOpened(self):  # noqa: N802 — imita la API de cv2
        return self.opened

    def read(self):
        if self.results:
            return self.results.pop(0)
        return (False, None)

    def release(self):
        self.released = True


def _capture(results, clock=None, sleeps=None, opened=True, **kwargs):
    """Crea un LatestFrameCapture determinista (sin hilo, sleep falso)."""
    return LatestFrameCapture(
        "rtsp://user:secret@cam/stream",
        opener=lambda url, om, rm: FakeCap(results, opened=opened),
        clock=clock or Clock(),
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
        autostart=False,
        **kwargs,
    )


# ------------------------------------------------------------ último frame

def test_se_queda_con_el_ultimo_frame_y_cuenta_dropped():
    clock = Clock()
    cap = _capture([(True, "f0"), (True, "f1"), (True, "f2")], clock=clock)
    for _ in range(3):
        clock.advance(0.1)
        assert cap._step() is True

    # Los dos primeros fueron sustituidos antes de que el consumidor los leyera.
    assert cap.frames_read == 3
    assert cap.dropped == 2

    ok, frame, ts, dropped = cap.read_latest(0.0)
    assert ok is True and frame == "f2"
    assert dropped == 2
    assert ts == pytest.approx(1000.3)
    # Tras consumir, no hay frame nuevo pendiente.
    assert cap.read_latest(0.0)[0] is False


def test_capture_lag_mide_retraso_real_de_captura():
    clock = Clock()
    cap = _capture([(True, "f")], clock=clock)
    clock.advance(0.0)
    cap._step()
    clock.advance(100.0)          # el consumidor llega 100 s tarde
    ok, _frame, ts, _dropped = cap.read_latest(0.0)
    assert ok is True
    assert cap.capture_lag_s == pytest.approx(100.0)
    assert ts == pytest.approx(1000.0)


def test_read_latest_sin_frame_devuelve_false():
    cap = _capture([])
    ok, frame, ts, dropped = cap.read_latest(0.0)
    assert ok is False and frame is None and ts == 0.0 and dropped == 0


# -------------------------------------------------------------- reconexión

def test_reconecta_tras_fallo_de_lectura():
    clock = Clock()
    secuencias = [[(True, "a"), (False, None)], [(True, "b")]]
    caps: list[FakeCap] = []

    def opener(url, om, rm):
        seq = secuencias[len(caps)] if len(caps) < len(secuencias) else []
        c = FakeCap(seq)
        caps.append(c)
        return c

    cap = LatestFrameCapture(
        "rtsp://h/s", opener=opener, clock=clock,
        sleep=lambda s: None, autostart=False)

    assert cap._step() is True            # publica "a"
    assert cap._step() is False           # lectura vacía -> reconecta
    assert cap.reconnects == 1
    assert cap.last_error == "lectura RTSP vacía"

    assert cap._step() is True            # nueva captura publica "b"
    ok, frame, _ts, _dropped = cap.read_latest(0.0)
    assert ok is True and frame == "b"
    assert cap.frames_read == 2


def test_error_de_apertura_no_filtra_credenciales():
    def opener(url, om, rm):
        raise RuntimeError(f"no abre {url}")

    cap = LatestFrameCapture(
        "rtsp://user:secret@cam/stream", opener=opener,
        clock=Clock(), sleep=lambda s: None, autostart=False)
    assert cap._step() is False
    assert cap.reconnects == 1
    assert "secret" not in cap.last_error
    assert "rtsp://" not in cap.last_error


# ----------------------------------------------------------------- backoff

def test_backoff_duplica_hasta_el_tope():
    sleeps: list[float] = []
    cap = _capture([], sleeps=sleeps, backoff_s=1.0, backoff_max_s=5.0)
    for _ in range(4):
        cap._step()
    assert sleeps == [1.0, 2.0, 4.0, 5.0]
    assert cap.reconnects == 4


def test_stop_interrumpe_backoff_largo():
    # Usa time.sleep real (vía Event.wait) con backoff de 30 s; stop() debe cortar.
    cap = LatestFrameCapture(
        "rtsp://h/s", opener=lambda url, om, rm: FakeCap([]),
        backoff_s=30.0, backoff_max_s=30.0, autostart=True)
    time.sleep(0.1)
    t0 = time.monotonic()
    cap.stop()
    assert time.monotonic() - t0 < 2.0
    assert cap._thread is not None and not cap._thread.is_alive()


# ---------------------------------------------------- integración con worker

class FakeLatest:
    """Capturador falso para el worker (interfaz read_latest/stop)."""

    def __init__(self, frames, dropped=0):
        self.frames = list(frames)
        self.reconnects = 0
        self.dropped = dropped
        self.last_error = ""
        self.last_frame_ts = 0.0
        self.stopped = False

    def read_latest(self, timeout=0.0):
        if self.frames:
            ts, frame = self.frames.pop(0)
            self.last_frame_ts = ts
            return (True, frame, ts, self.dropped)
        return (False, None, 0.0, self.dropped)

    def stop(self):
        self.stopped = True


def test_worker_usa_capture_factory_y_frame_ts_real():
    from motor.core.candidate_selector import CandidateSelector, SelectorConfig
    from motor.core.stream_buffer import StreamRingBuffer
    from motor.stream_camera_worker import CameraWorker

    class Motion:
        def process(self, frame):
            return (1, True)

    creadas: list[FakeLatest] = []

    def factory(url, om, rm):
        cap = FakeLatest([(111.0, "f0"), (222.0, "f1")], dropped=7)
        creadas.append(cap)
        return cap

    w = CameraWorker(
        local_id=1, camera_id="17", url="rtsp://h/s",
        buffer=StreamRingBuffer(max_seconds=60, max_bytes=10_000_000),
        selector=CandidateSelector(SelectorConfig(bucket_ms=500)),
        on_candidate=lambda c: None, on_event_closed=lambda e: None,
        motion_detector=Motion(), encoder=lambda f: b"j" * 10,
        resize=lambda f: f, quality_fn=lambda f: 0.0,
        fps=1000, capture_factory=factory,
    )
    processed = w.run(max_frames=2)

    assert processed == 2
    assert w.frames == 2
    assert w.last_frame_ts == pytest.approx(222.0)   # instante de CAPTURA
    assert w.capture_dropped == 7
    assert w.capture_lag_s >= 0.0
    assert creadas and creadas[0].stopped is True


def test_runner_status_expone_metricas_de_captura(tmp_path):
    from motor.stream_runner import CameraSpec, StreamRunner

    spec = CameraSpec(local_id=1, camera_id="17", url="rtsp://h/s")
    runner = StreamRunner([spec], mode="shadow", spool_root=str(tmp_path))
    cam = runner.status()["cameras"][0]
    assert "capture_dropped" in cam and "capture_lag_s" in cam
    assert cam["capture_dropped"] == 0
    assert runner.capture_tcp is True


def test_runner_capture_tcp_se_puede_desactivar(tmp_path, monkeypatch):
    from motor.stream_runner import CameraSpec, StreamRunner
    import motor.core.stream_capture as sc

    visto = {}

    class CapFalsa:
        def __init__(self, url, **kw):
            visto.update(kw)
            self.rtsp_transport = kw.get("rtsp_transport")
            self.n_threads = kw.get("n_threads")

        def stop(self):
            pass

    monkeypatch.setattr(sc, "LatestFrameCapture", CapFalsa)
    spec = CameraSpec(local_id=1, camera_id="17", url="rtsp://h/s")
    runner = StreamRunner([spec], mode="shadow", spool_root=str(tmp_path),
                          capture_tcp=False)
    assert runner.capture_tcp is False
    # La fábrica se construye y fija el transporte UDP.
    factory = runner._make_capture_factory(spec)
    cap = factory("rtsp://h/s", 1000, 1000)
    assert cap.rtsp_transport == "udp"
    assert cap.n_threads == runner.decoder_threads
    assert visto["startup_delay_s"] >= 0.0


# --------------------------------------------------- endurecimiento (2026-12)

def test_hilos_del_decoder_llegan_al_opener_por_defecto(monkeypatch):
    from motor.core import stream_capture as sc

    visto = {}

    def opener_falso(url, om, rm, n_threads=0):
        visto.update(url=url, n_threads=n_threads, om=om, rm=rm)
        return FakeCap([])

    monkeypatch.setattr(sc, "_default_opener", opener_falso)
    import os
    previo = os.environ.get(sc._ENV_KEY)
    try:
        cap = sc.LatestFrameCapture("rtsp://h/s", n_threads=1, autostart=False)
        cap._step()
        assert visto["n_threads"] == 1
        assert visto["om"] == cap.open_timeout_ms
    finally:
        if previo is None:
            os.environ.pop(sc._ENV_KEY, None)
        else:
            os.environ[sc._ENV_KEY] = previo


def test_backoff_con_jitter_dentro_del_rango():
    import random

    sleeps: list[float] = []
    cap = _capture([], sleeps=sleeps, backoff_s=10.0, backoff_max_s=10.0,
                   backoff_jitter=0.25, rng=random.Random(7))
    for _ in range(5):
        cap._step()
    assert len(sleeps) == 5
    for s in sleeps:
        assert 7.5 <= s <= 12.5


def test_backoff_no_se_reinicia_tras_un_solo_frame():
    clock = Clock()
    sleeps: list[float] = []
    secuencias = [[(False, None)], [(True, "f"), (False, None)]]
    caps: list[FakeCap] = []

    def opener(url, om, rm):
        seq = secuencias[len(caps)] if len(caps) < len(secuencias) else []
        c = FakeCap(seq)
        caps.append(c)
        return c

    cap = LatestFrameCapture(
        "rtsp://h/s", opener=opener, clock=clock, sleep=sleeps.append,
        autostart=False, backoff_s=1.0, backoff_max_s=30.0,
        stable_reset_s=30.0)
    assert cap._step() is False           # fallo inicial -> backoff base
    assert sleeps == [1.0]
    assert cap._step() is True            # un frame bueno NO reinicia
    assert cap._step() is False           # nuevo corte -> backoff duplicado
    assert sleeps == [1.0, 2.0]


def test_backoff_se_reinicia_tras_conexion_estable():
    clock = Clock()
    sleeps: list[float] = []
    secuencias = [[(False, None)], [(True, "f"), (False, None)]]
    caps: list[FakeCap] = []

    def opener(url, om, rm):
        seq = secuencias[len(caps)] if len(caps) < len(secuencias) else []
        c = FakeCap(seq)
        caps.append(c)
        return c

    cap = LatestFrameCapture(
        "rtsp://h/s", opener=opener, clock=clock, sleep=sleeps.append,
        autostart=False, backoff_s=1.0, backoff_max_s=30.0,
        stable_reset_s=5.0)
    cap._step()                           # fallo -> 1 s
    clock.advance(10.0)
    cap._step()                           # frame bueno: tramo estable
    clock.advance(10.0)                   # 10 s > stable_reset_s
    cap._step()                           # corte tras estabilidad -> 1 s
    assert sleeps == [1.0, 1.0]


def test_arranque_escalonado_antes_de_leer():
    sleeps: list[float] = []
    cap = LatestFrameCapture(
        "rtsp://h/s", opener=lambda u, om, rm: FakeCap([]),
        sleep=sleeps.append, startup_delay_s=5.0, autostart=False)
    lecturas: list[int] = []

    def step():
        lecturas.append(1)
        cap.stop()
        return False

    cap._step = step
    cap._loop()
    assert sleeps and sleeps[0] == 5.0
    assert lecturas == [1]


def test_stats_incluye_metricas_nuevas():
    clock = Clock()
    cap = _capture([(True, "f")], clock=clock)
    cap._step()
    st = cap.stats()
    assert st["frames_read"] == 1
    assert "decoded_total" in st and "reconnect_reasons" in st
    assert "decoded_fps_15s" in st
