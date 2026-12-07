"""Tests del capturador aislado por proceso — motor/tests/test_stream_capture_isolated.py

El proceso hijo se simula con un hilo que habla el MISMO protocolo (layout,
slots compartidos, frames, stats) y un opener falso que entrega arrays numpy.
Así se ejercitan de verdad la memoria compartida, la secuencia, la sustitución
del frame viejo y el reinicio del hijo, sin cámara ni spawn real.
"""
from __future__ import annotations

import time

import numpy as np
import pytest

from motor.stream_capture_isolated import (
    IsolatedFrameCapture,
    _child_loop,
)


class FakeCam:
    """Captura falsa: entrega ``(ok, frame)`` de una lista y luego vacío."""

    def __init__(self, frames, pausa: float = 0.001):
        self.frames = list(frames)
        self.pausa = pausa
        self.released = False

    def isOpened(self):  # noqa: N802 — imita cv2
        return True

    def read(self):
        if self.pausa:
            time.sleep(self.pausa)
        if not self.frames:
            return (False, None)
        return (True, self.frames.pop(0))

    def get(self, _prop):
        return 0

    def release(self):
        self.released = True


def _frames(n=6, shape=(6, 8, 3)):
    return [np.full(shape, i % 250, dtype=np.uint8) for i in range(n)]


def _captura(opener, **kwargs) -> IsolatedFrameCapture:
    base = dict(
        opener=opener, read_timeout_ms=100, backoff_s=0.01,
        backoff_max_s=0.02, startup_delay_s=0.0,
    )
    base.update(kwargs)
    return IsolatedFrameCapture("rtsp://user:secret@h/s", **base)


def _esperar_frame(cap, timeout=5.0):
    limite = time.time() + timeout
    while time.time() < limite:
        ok, frame, ts, _dropped = cap.read_latest(0.2)
        if ok:
            return frame, ts
    return None, None


# ------------------------------------------------------------ entrega

def test_entrega_el_ultimo_frame():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(6)))
    try:
        frame, ts = _esperar_frame(cap)
        assert frame is not None
        assert frame.shape == (6, 8, 3)
        assert ts and ts > 0
    finally:
        cap.stop()


def test_consumer_lento_cuenta_reemplazos():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(40, shape=(4, 4, 3))))
    try:
        assert _esperar_frame(cap)[0] is not None
        time.sleep(0.4)                 # el hijo publica sin que el padre lea
        st = cap.stats()
        assert st["replaced_total"] > 0
        assert st["dropped"] == st["replaced_total"]
    finally:
        cap.stop()


def test_sin_frame_devuelve_false_sin_bloquear():
    cap = _captura(lambda u, om, rm: FakeCam([]))
    try:
        t0 = time.monotonic()
        ok, frame, ts, dropped = cap.read_latest(0.05)
        assert ok is False and frame is None and ts == 0.0 and dropped == 0
        assert time.monotonic() - t0 < 2.0
    finally:
        cap.stop()


# ------------------------------------------------------- cambio de formato

def test_cambio_de_resolucion_renegocia_slots():
    class CamMixta(FakeCam):
        def __init__(self):
            super().__init__(_frames(4, (4, 5, 3)) + _frames(6, (8, 10, 3)))

    cap = _captura(lambda u, om, rm: CamMixta())
    try:
        formas = set()
        limite = time.time() + 5.0
        while time.time() < limite and (8, 10, 3) not in formas:
            ok, frame, _ts, _d = cap.read_latest(0.2)
            if ok:
                formas.add(frame.shape)
        assert (8, 10, 3) in formas
        assert cap.stats()["format_changes"] >= 1
    finally:
        cap.stop()


# ---------------------------------------------------------- aislamiento

def test_una_camara_rota_no_impide_la_otra():
    def opener_roto(u, om, rm):
        raise RuntimeError(f"no abre {u}")

    rota = _captura(opener_roto)
    buena = _captura(lambda u, om, rm: FakeCam(_frames(30)))
    try:
        assert _esperar_frame(buena)[0] is not None
        time.sleep(0.4)
        # La rota reintenta dentro de su propio hijo, sin colgar a la buena.
        assert rota.read_latest(0.05)[0] is False
        st_rota = rota.stats()
        assert st_rota["reconnect_count"] >= 1
        assert "rtsp://" not in str(st_rota)
        assert _esperar_frame(buena)[0] is not None
    finally:
        rota.stop()
        buena.stop()


def test_hijo_que_muere_se_reinicia_solo():
    llamadas = {"n": 0}

    def hijo_que_muere(conn, stop_evt, cfg, opener=None):
        llamadas["n"] += 1
        return

    cap = _captura(lambda u, om, rm: FakeCam([]), child=hijo_que_muere,
                   backoff_s=0.05, backoff_max_s=0.1)
    try:
        limite = time.time() + 3.0
        while time.time() < limite and cap.stats()["child_restarts"] < 2:
            time.sleep(0.05)
        assert llamadas["n"] >= 2
        assert cap.stats()["child_restarts"] >= 2
    finally:
        cap.stop()


# ------------------------------------------------------------- estado

def test_stats_no_expone_url_y_trae_metricas():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(10)))
    try:
        assert _esperar_frame(cap)[0] is not None
        time.sleep(0.6)                 # deja llegar un snapshot de stats
        st = cap.stats()
        texto = str(st)
        assert "rtsp://" not in texto and "secret" not in texto
        assert st["backend"] == "isolated"
        assert st["decoder_threads"] == 1  # el hijo limita por defecto
        assert st["decoded_total"] >= 1
        assert "time_to_first_frame_s" in st
        assert st["frames_read"] == st["decoded_total"]
    finally:
        cap.stop()


def test_stop_libera_hilos_y_memoria():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(10)))
    assert _esperar_frame(cap)[0] is not None
    cap.stop()
    assert cap._shm is None
    assert cap._proc is not None and not cap._proc.is_alive()
    assert cap._supervisor is not None and not cap._supervisor.is_alive()
    assert cap.metrics.snapshot()["state"] == "stopped"


def test_stop_es_idempotente():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(3)))
    assert _esperar_frame(cap)[0] is not None
    cap.stop()
    cap.stop()


# ----------------------------------------------------- spawn real (proceso)

def _opener_spawn(url, om, rm):
    """Opener de módulo (picklable para spawn): frames sintéticos a ~100 fps."""
    return FakeCam(_frames(80, shape=(4, 4, 3)), pausa=0.01)


def test_spawn_real_entrega_frames_y_cierra_limpio():
    import multiprocessing as mp

    from motor.stream_capture_isolated import _ProcessHandle

    ctx = mp.get_context("spawn")

    def spawn(cfg, conn, stop_evt):
        proc = ctx.Process(target=_child_loop,
                           args=(conn, stop_evt, cfg, _opener_spawn),
                           daemon=True)
        return _ProcessHandle(proc)

    cap = IsolatedFrameCapture(
        "rtsp://user:secret@h/s", spawn=spawn, read_timeout_ms=300,
        backoff_s=0.05, backoff_max_s=0.1)
    try:
        frame, ts = _esperar_frame(cap, timeout=15.0)
        assert frame is not None and frame.shape == (4, 4, 3)
        assert ts and ts > 0
        st = cap.stats()
        assert "rtsp://" not in str(st)
        assert st["backend"] == "isolated"
    finally:
        cap.stop()
    assert cap._proc is not None and not cap._proc.is_alive()


def test_seq_se_reinicia_al_relanzar_el_hijo():
    """Regresión: tras reiniciar el hijo, sus frames (seq desde 1) se aceptan."""
    from motor.stream_capture_isolated import _ShmPair

    cap = _captura(lambda u, om, rm: FakeCam([]), autostart=False)
    pair = _ShmPair((2, 2, 3))
    pair.read = lambda slot: np.zeros((2, 2, 3), np.uint8)
    try:
        with cap._cond:
            cap._shm = pair
            cap._has_new = False
        cap._aplicar_frame({"t": "frame", "seq": 50, "slot": 0,
                            "ts": time.time()})
        assert cap.read_latest(0.0)[0] is True
        # El hijo muere y se relanza: la secuencia vuelve a 1.
        cap._reset_sequence()
        cap._aplicar_frame({"t": "frame", "seq": 1, "slot": 0,
                            "ts": time.time()})
        assert cap.read_latest(0.0)[0] is True
    finally:
        with cap._cond:
            cap._shm = None
        pair.close()


def test_reconnect_y_frames_read_expuestos_como_atributos():
    cap = _captura(lambda u, om, rm: FakeCam(_frames(10)))
    try:
        assert _esperar_frame(cap)[0] is not None
        # Los totales del hijo llegan en su snapshot periódico (~0,5 s).
        limite = time.time() + 3.0
        while time.time() < limite and cap.frames_read < 1:
            time.sleep(0.05)
        assert isinstance(cap.reconnects, int)
        assert cap.frames_read >= 1
        assert cap.last_error == ""
    finally:
        cap.stop()


def test_stderr_del_hijo_se_clasifica_por_camara():
    cap = _captura(lambda u, om, rm: FakeCam([]), autostart=False)
    try:
        with open(cap._stderr_path, "w", encoding="utf-8") as fh:
            fh.write("[hevc @ 0x1] Error splitting the input into NAL units\n")
            fh.write("Could not find ref with POC 12\n")
            fh.write("linea parcial sin salto")
        cap._drenar_stderr()
        cats = cap.metrics.snapshot()["errors_by_category"]
        assert cats.get("hevc_split_nal") == 1
        assert cats.get("hevc_missing_ref") == 1
        # La línea incompleta no se procesa hasta que termine.
        cap._drenar_stderr()
        cats = cap.metrics.snapshot()["errors_by_category"]
        assert cats.get("hevc_missing_ref") == 1
        # Al completarse, se procesa una única vez.
        with open(cap._stderr_path, "a", encoding="utf-8") as fh:
            fh.write("\n")
        cap._drenar_stderr()
        cats = cap.metrics.snapshot()["errors_by_category"]
        assert cats.get("unknown") == 1
        # Sin URL en el estado público aunque el stderr la traiga.
        with open(cap._stderr_path, "a", encoding="utf-8") as fh:
            fh.write("fallo rtsp://u:secret@h/s\n")
        cap._drenar_stderr()
        assert "rtsp://" not in str(cap.stats())
        assert "secret" not in str(cap.stats())
    finally:
        try:
            import os
            os.unlink(cap._stderr_path)
        except OSError:
            pass
