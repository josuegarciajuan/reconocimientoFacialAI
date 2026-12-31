"""V4.12 — los taps HQ siguen a la captura: una cámara caída (sin fotogramas)
no mantiene abierta una conexión RTSP principal solo para su ventana HQ.
"""
import time
from types import SimpleNamespace

from motor.core.hq_history import HistoryConfig, MainHistoryService
from motor.stream_runner import StreamRunner


class _Tap:
    def __init__(self, taps, name="tap"):
        self.name = name
        self.started = 0
        self.stopped = 0
        taps.append(self)

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1


def _svc():
    creados = []
    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        require_geometry=False, post_wait_max_s=0.0,
                        max_pending=4)
    svc = MainHistoryService(
        on_candidate=lambda *a: None, decoder=lambda *a, **k: [],
        analyzer=lambda img: [], cfg=cfg, start_worker=False,
        tap_factory=lambda url, cb, name="x": _Tap(creados, name))
    svc.start([{"camera_id": str(35 + i), "local_id": 3,
                "url": f"rtsp://h/stream?channel={i+1}&subtype=1"}
               for i in range(3)])
    return svc, creados


def test_set_tap_activo_para_y_reabre_el_tap():
    svc, creados = _svc()
    assert len(svc.taps) == 3 and len(creados) == 3
    # Cámara caída: se para su tap y sale del mapa (no se reintenta).
    assert svc.set_tap_activo("35", False) is True
    assert "35" not in svc.taps
    assert creados[0].stopped == 1
    assert svc.por_camara["35"].get("tap_suspendido") is True
    # Repetir no hace nada.
    assert svc.set_tap_activo("35", False) is False
    # Vuelve la captura: se abre un tap nuevo.
    assert svc.set_tap_activo("35", True) is True
    assert "35" in svc.taps and len(creados) == 4
    assert svc.por_camara["35"].get("tap_suspendido") is False
    # Repetir no duplica taps.
    assert svc.set_tap_activo("35", True) is False
    assert len(creados) == 4
    # Cámara desconocida: no rompe.
    assert svc.set_tap_activo("999", True) is False


def test_el_spec_y_el_buffer_se_conservan_al_suspender():
    svc, _ = _svc()
    ring = svc.buffers["36"]
    svc.set_tap_activo("36", False)
    assert svc.buffers["36"] is ring
    assert "36" in svc._specs
    svc.set_tap_activo("36", True)
    assert svc.buffers["36"] is ring
    assert "36" in svc.taps


def test_runner_reconcilia_taps_por_edad_del_ultimo_fotograma():
    class _Svc:
        def __init__(self):
            self.calls = []

        def set_tap_activo(self, cid, activo):
            self.calls.append((cid, activo))
            return True

    svc = _Svc()
    now = time.time()
    runner = SimpleNamespace(hq_history_service=svc,
                             _TAP_SIN_FRAMES_S=60.0,
                             started_at=now - 3600.0)
    cams = [
        {"camera_id": "14", "last_frame_ts": now - 2.0},     # viva
        {"camera_id": "35", "last_frame_ts": None},           # nunca conectó
        {"camera_id": "36", "last_frame_ts": now - 120.0},    # caída
        {"camera_id": "37", "last_frame_ts": 0},              # sin dato
    ]
    StreamRunner._reconciliar_taps_hq(runner, cams, now)
    assert svc.calls == [("14", True), ("35", False),
                         ("36", False), ("37", False)]


def test_runner_no_suspende_taps_en_el_arranque():
    class _Svc:
        def __init__(self):
            self.calls = []

        def set_tap_activo(self, cid, activo):
            self.calls.append((cid, activo))
            return True

    svc = _Svc()
    now = time.time()
    runner = SimpleNamespace(hq_history_service=svc,
                             _TAP_SIN_FRAMES_S=60.0,
                             started_at=now - 10.0)
    StreamRunner._reconciliar_taps_hq(
        runner, [{"camera_id": "14", "last_frame_ts": 0}], now)
    assert svc.calls == []


def test_runner_sin_servicio_hq_no_falla():
    runner = SimpleNamespace(hq_history_service=None, _TAP_SIN_FRAMES_S=60.0)
    StreamRunner._reconciliar_taps_hq(
        runner, [{"camera_id": "14", "last_frame_ts": time.time()}])
