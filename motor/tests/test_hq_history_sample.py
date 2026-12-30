"""V4.12 — muestreo de decodificación del HQ histórico."""
import numpy as np
import cv2

from motor.core import hq_frame_provider as hp


def _jpeg():
    ok, buf = cv2.imencode(".jpg", np.zeros((16, 16, 3), dtype=np.uint8))
    assert ok
    return buf.tobytes()


class _Pkt:
    def __init__(self, ts, kf=False):
        self.ts = ts
        self.keyframe = kf
        self.data = b"\x00\x00\x00\x01\x65" + b"x" * 10
        self.seq = 0
        self.codec = "h264"


def _pkg():
    return {"packets": [_Pkt(0.0, True), _Pkt(0.5), _Pkt(1.0)],
            "codec": "h264", "codec_params": None}


def test_sin_flag_sin_muestreo(monkeypatch):
    visto = {}

    def fake(ffmpeg_bin, data, fmt, **kw):
        visto.update(kw)
        return {"jpegs": [_jpeg()], "pts": [0.0], "fps": 25.0, "tiempos": [0.0],
                "info": {}, "detalle": "", "fmt": fmt}

    monkeypatch.delenv("RF_HQ_HISTORY_SAMPLE_FPS", raising=False)
    monkeypatch.setattr(hp, "_decodificar_con_fallbacks", fake)
    hp.decodificar_ventana_ffmpeg(_pkg(), 0.0, 1.0, timeout_s=5.0)
    assert visto.get("vf_prefix", "") == ""


def test_con_flag_muestrea_y_no_exige_recuento(monkeypatch):
    visto = {}

    def fake(ffmpeg_bin, data, fmt, **kw):
        visto.update(kw)
        return {"jpegs": [_jpeg()], "pts": [0.0], "fps": 25.0, "tiempos": [0.0],
                "info": {}, "detalle": "", "fmt": fmt}

    monkeypatch.setenv("RF_HQ_HISTORY_SAMPLE_FPS", "2")
    monkeypatch.setattr(hp, "_decodificar_con_fallbacks", fake)
    hp.decodificar_ventana_ffmpeg(_pkg(), 0.0, 1.0, timeout_s=5.0)
    assert visto["vf_prefix"] == "fps=2"
    assert visto["expected_frames"] is None


def test_filtro_ffmpeg_orden(monkeypatch):
    capturado = {}

    def fake_run(cmd, data, restante, max_output):
        capturado["cmd"] = list(cmd)
        return b"", b"showinfo", 0, None

    monkeypatch.setattr(hp, "_run_ffmpeg_acotado", fake_run)
    hp._probar_decode("ffmpeg", b"x", "h264", timeout_s=1.0,
                      showinfo=True, normalizar=False, vf_prefix="fps=2")
    vf = capturado["cmd"][capturado["cmd"].index("-vf") + 1]
    assert vf == "fps=2,showinfo"
