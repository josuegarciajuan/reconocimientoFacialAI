"""V4.12 — el recorte de región de la ventana HQ usa su propio detector.

`_analizar_region_nativa` ya lleva el recorte a resolución nativa; pasarle el
detector del frame completo (1280) lo ampliaba y costaba ~4x por ventana.
"""
from types import SimpleNamespace

import numpy as np

from motor.core.hq_history import HistoryConfig, MainHistoryService
from motor.stream_runner import StreamRunner


class _Tap:
    def start(self):
        pass

    def stop(self):
        pass


def test_runner_analizador_crop_usa_crop_det_size():
    usados = []

    class _W:
        det_size_high = (1280, 1280)

        def _analyze_generic(self, img, ds, score):
            usados.append(ds)
            return []

    runner = object.__new__(StreamRunner)
    runner.inference_worker = _W()
    runner._capture_cfg = lambda: SimpleNamespace(crop_det_size=640)
    img = np.zeros((64, 64, 3), np.uint8)
    res = StreamRunner._hq_history_analyzer_crop(runner, img)
    assert usados == [640]
    assert res["status"] == "detector_ok_empty"
    # El de frame completo sigue a det_size_high (1280).
    StreamRunner._hq_history_analyzer(runner, img)
    assert usados == [640, 1280]


def test_region_nativa_prefiere_el_analizador_de_recorte(monkeypatch):
    vistos = {"crop": 0, "frame": 0}

    def analizador_frame(img):
        vistos["frame"] += 1
        return {"status": "ok_faces", "faces": []}

    def analizador_crop(img):
        vistos["crop"] += 1
        return {"status": "ok_empty", "faces": []}

    cfg = HistoryConfig(enabled=True, window_s=45.0, max_window_s=60.0,
                        pre_s=1.0, post_s=2.5, max_decode=1, max_frames=24,
                        require_geometry=False, post_wait_max_s=0.0,
                        max_pending=4)
    svc = MainHistoryService(
        on_candidate=lambda *a: None, decoder=lambda *a, **k: [],
        analyzer=analizador_frame, cfg=cfg, start_worker=False,
        tap_factory=lambda *a, **k: _Tap())
    svc._analyzer_crop = analizador_crop
    import motor.core.hq_history as hq

    monkeypatch.setattr(hq, "map_roi_a_main",
                        lambda roi, geom, sub, main: (0.2, 0.2, 0.6, 0.6))
    img = np.zeros((200, 200, 3), np.uint8)
    req = SimpleNamespace(samples=(), roi_norm=(0.2, 0.2, 0.6, 0.6))
    out = svc._analizar_region_nativa(analizador_frame, img, req, object(),
                                      1.0, (200, 200), (100, 100))
    assert out == []
    assert vistos["crop"] == 1 and vistos["frame"] == 0
    assert svc.counters["hq_region_crop_calls"] == 1
