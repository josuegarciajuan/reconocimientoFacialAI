"""V4.12 — la pasada ALTA del stream usa su propio det_size (960) sin tocar
el detector de la ventana HQ (1280) ni el escalado de recorte (640).
"""
import pathlib
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.stream_runner import StreamRunner


def test_stream_det_high_entorno_sobre_dotenv(tmp_path, monkeypatch):
    from motor.stream_runner import _env_flag_int

    # La unit systemd lo pasa por entorno: debe ganar al `.env` y al default.
    monkeypatch.setenv("RF_STREAM_DET_HIGH", "960")
    assert _env_flag_int("RF_STREAM_DET_HIGH", 0) == 960
    monkeypatch.delenv("RF_STREAM_DET_HIGH", raising=False)
    # `.env` del proyecto (ruta por defecto) sin el flag -> default.
    assert _env_flag_int("RF_STREAM_DET_HIGH", 0) in (0, 960)
    # Config expone el campo (leído de `.env`), default 0 = usar det_size.
    cfg = Config.from_env(str(tmp_path))
    assert cfg.stream_det_high == 0


def test_units_llevan_la_pasada_alta_a_960():
    raiz = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "systemd"
    for nombre in ("rf-stream.service", "rf-stream-viavalentia.service"):
        texto = (raiz / nombre).read_text(encoding="utf-8")
        activas = [ln.strip() for ln in texto.splitlines()
                   if ln.strip() and not ln.strip().startswith("#")]
        assert "Environment=RF_STREAM_DET_HIGH=960" in activas


def _runner(det_high_worker=1280, hq=None):
    usados = []

    class _W:
        det_size_high = (det_high_worker, det_high_worker)

        def _analyze_generic(self, img, ds, score):
            usados.append(ds)
            return []

    r = object.__new__(StreamRunner)
    r.inference_worker = _W()
    if hq is not None:
        r._hq_hist_det_size = hq
    return r, usados


def test_ventana_hq_conserva_su_detector_propio():
    img = np.zeros((32, 32, 3), np.uint8)
    # Aunque el worker haya bajado `det_size_high` a 960 (pasada alta del
    # stream), la ventana HQ usa su propio 1280.
    r, usados = _runner(det_high_worker=960, hq=1280)
    StreamRunner._hq_history_analyzer(r, img)
    assert usados == [1280]
    # Sin tamaño propio, hereda el del worker (comportamiento previo).
    r2, usados2 = _runner(det_high_worker=960)
    StreamRunner._hq_history_analyzer(r2, img)
    assert usados2 == [960]
