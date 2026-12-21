"""T09(a) (V4.3): presupuesto global de taps retro y de decodificaciones."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest


class _Spec:
    def __init__(self, cid):
        self.camera_id = str(cid)
        self.url = f"rtsp://u:p@h/cam?channel=1&subtype=0"


class _FakeTap:
    creados = []

    def __init__(self, url, on_packet, *, name="retro"):
        self.url = url
        self.name = name
        self.started = False
        _FakeTap.creados.append(self)

    def start(self):
        self.started = True

    def stop(self):
        pass


def test_tope_global_de_taps_y_decodes(monkeypatch):
    from motor.core import hq_frame_provider
    from motor.stream_runner import StreamRunner

    _FakeTap.creados = []
    monkeypatch.setattr(hq_frame_provider, "FFmpegPacketTap", _FakeTap)
    monkeypatch.setenv("RF_F4_RETRO_MAX_TAPS", "2")
    monkeypatch.setenv("RF_F4_RETRO_MAX_DECODE", "2")

    # Decoder falso que mide concurrencia máxima.
    estado = {"act": 0, "max": 0}
    lock = threading.Lock()

    def dec_falso(pkg, t0, t1, timeout_s=30.0):
        with lock:
            estado["act"] += 1
            estado["max"] = max(estado["max"], estado["act"])
        time.sleep(0.2)
        with lock:
            estado["act"] -= 1
        return {"ok": True}

    monkeypatch.setattr(hq_frame_provider, "decodificar_ventana_ffmpeg", dec_falso)

    svc = SimpleNamespace(global_activo=True, camaras_activas=set(),
                          decoder=None, registrar_paquete=lambda *a, **k: None)
    self_obj = SimpleNamespace(_retro_taps={}, retro_service=svc)
    specs = [_Spec(i) for i in range(14, 19)]
    StreamRunner._iniciar_retro_taps(self_obj, specs)
    assert len(self_obj._retro_taps) == 2  # tope global
    assert all(t.started for t in self_obj._retro_taps.values())
    assert getattr(self_obj, "_retro_taps_limited", 0) == 3

    # Decode del servicio con semáforo global máx 2.
    hilos = [threading.Thread(target=svc.decoder, args=({}, 0, 1))
             for _ in range(5)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=5)
    assert estado["max"] <= 2
    assert estado["act"] == 0


def test_sin_tope_para_listas_pequenas(monkeypatch):
    from motor.core import hq_frame_provider
    from motor.stream_runner import StreamRunner

    _FakeTap.creados = []
    monkeypatch.setattr(hq_frame_provider, "FFmpegPacketTap", _FakeTap)
    monkeypatch.delenv("RF_F4_RETRO_MAX_TAPS", raising=False)
    svc = SimpleNamespace(global_activo=True, camaras_activas=set(),
                          decoder=lambda *a, **k: None,
                          registrar_paquete=lambda *a, **k: None)
    self_obj = SimpleNamespace(_retro_taps={}, retro_service=svc)
    StreamRunner._iniciar_retro_taps(self_obj, [_Spec(1), _Spec(2), _Spec(3)])
    assert set(self_obj._retro_taps) == {"1", "2", "3"}
