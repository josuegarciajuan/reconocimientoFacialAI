"""Tests de las herramientas en directo (sin cámara ni modelo): probe y sombra."""
from __future__ import annotations

import json
import os
import threading

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from motor.scripts.stream_bench import live_probe, live_shadow  # noqa: E402


# ---------------------------------------------------------------- probe
class FakeCapture:
    """VideoCapture falso: entrega frames sintéticos y simula cortes de stream."""

    def __init__(self, frames=None, fail_after=None):
        self.frames = frames or 5
        self.fail_after = fail_after
        self.i = 0

    def isOpened(self):
        return True

    def read(self):
        self.i += 1
        if self.fail_after is not None and self.i > self.fail_after:
            return False, None
        img = np.full((120, 160, 3), 30, np.uint8)
        if self.i % 2 == 0:                       # alterna para simular movimiento
            img[40:80, 40:80] = 200
        return True, img

    def release(self):
        return None


def test_camaras_desde_casa_filtra_y_descarta_no_rtsp(monkeypatch):
    payload = json.dumps([
        {"cam": "14", "url_conexion": "rtsp://x", "fps": 12},
        {"cam": "15", "url_conexion": "", "fps": 12},
        {"cam": "16", "url_conexion": "http://x", "fps": 12},
    ])
    monkeypatch.setattr(live_probe.subprocess, "run",
                        lambda *a, **kw: type("R", (), {"stdout": payload})())
    cams = live_probe.camaras_desde_casa()
    assert [c["cam"] for c in cams] == ["14"]
    assert [c["cam"] for c in live_probe.camaras_desde_casa({"16"})] == []


def test_probe_registra_motion_start_y_end(monkeypatch):
    monkeypatch.setattr(live_probe.cv2 if hasattr(live_probe, "cv2") else cv2,
                        "VideoCapture", lambda url: FakeCapture(frames=8))
    eventos = []

    cam = {"cam": "14", "url_conexion": "rtsp://x", "fps": 12, "sensibilidad": 1,
           "segundos_analizar": 1, "porcentaje_mov": 20, "dontCare": 5,
           "seg_antes": 0, "seg_despues": 0.2, "maximo_videos": 5,
           "threshold": 10, "blur": 5, "dilate": 1, "redimesionframe": 100}

    import time as _t
    p = live_probe.CameraProbe(cam, eventos.append, hasta=_t.time() + 1.5)
    p.sleep_s = 0.0
    t = threading.Thread(target=p.run)
    t.start()
    t.join(timeout=5)
    evs = [e["evento"] for e in eventos]
    assert "motion_start" in evs, evs
    assert "fin" in evs


def test_probe_sin_camaras_devuelve_error(monkeypatch, tmp_path):
    monkeypatch.setattr(live_probe, "camaras_desde_casa", lambda filtro=None: [])
    import sys
    argv = ["prog", "--out", str(tmp_path / "p.jsonl")]
    monkeypatch.setattr(sys, "argv", argv)
    assert live_probe.main() == 2


def test_probe_resumen_jsonl(monkeypatch, tmp_path):
    monkeypatch.setattr(live_probe, "camaras_desde_casa",
                        lambda filtro=None: [{"cam": "14", "url_conexion": "rtsp://x",
                                              "fps": 12}])
    monkeypatch.setattr(cv2, "VideoCapture", lambda url: FakeCapture(frames=3))
    out = tmp_path / "p.jsonl"
    import sys
    monkeypatch.setattr(sys, "argv", ["prog", "--out", str(out), "--minutes", "0.001",
                                      "--nice", "0"])
    live_probe.main()
    lineas = [json.loads(x) for x in out.read_text().splitlines() if x.strip()]
    assert any(l.get("evento") == "resumen" for l in lineas)
    res = [l for l in lineas if l.get("evento") == "resumen"][0]
    assert res["camaras"] == 1


# ---------------------------------------------------------------- galería/sombra
def test_galeria_match_y_margen(tmp_path):
    a = np.zeros(512, dtype=np.float32)
    a[0] = 1.0
    b = np.zeros(512, dtype=np.float32)
    b[1] = 1.0
    p = tmp_path / "g.json"
    p.write_text(json.dumps([
        {"person_id": 1, "label": "josue", "embedding": a.tolist()},
        {"person_id": 2, "label": "otro", "embedding": b.tolist()},
    ]))
    g = live_shadow.Gallery(str(p))
    label, score, margin = g.match(a)
    assert label == "josue" and score == pytest.approx(1.0, abs=1e-5)
    assert margin == pytest.approx(1.0, abs=1e-5)


def test_galeria_vacia_no_identifica():
    g = live_shadow.Gallery(None)
    assert g.labels == []
    assert g.match(np.zeros(512)) == (None, 0.0, 0.0)


def test_galeria_normaliza_vectores(tmp_path):
    v = np.zeros(512, dtype=np.float32)
    v[0] = 25.0
    p = tmp_path / "g.json"
    p.write_text(json.dumps([{"label": "x", "embedding": v.tolist()}]))
    g = live_shadow.Gallery(str(p))
    assert float(np.linalg.norm(g.matrix[0])) == pytest.approx(1.0, abs=1e-6)


def test_politica_cfg_a_d_e():
    a = live_shadow._politica_cfg("A@5", 12.0)
    assert a.every == 5 and a.fps == 12.0
    d = live_shadow._politica_cfg("D", 12.0)
    assert d.name == "D_quality"
    e = live_shadow._politica_cfg("E@0.5", 12.0)
    assert e.window_s == 0.5
    with pytest.raises(SystemExit):
        live_shadow._politica_cfg("Z", 12.0)


def test_cpu_pct_devuelve_numero():
    v = live_shadow._cpu_pct()
    assert isinstance(v, float) and v >= 0.0


# ---------------------------------------------------------------- galería (constructor)
def test_construir_promedia_y_normaliza():
    import numpy as np

    from motor.scripts.stream_bench.build_gallery import construir

    v1 = np.zeros(512, dtype=np.float32)
    v1[0] = 1.0
    v2 = np.zeros(512, dtype=np.float32)
    v2[0] = 1.0
    v2[1] = 0.2
    cand = [{"embedding": v1, "sharp": 100, "width": 120, "clip": "a"},
            {"embedding": v2, "sharp": 90, "width": 110, "clip": "b"}]
    emb, info = construir(cand, keep=10)
    assert emb is not None
    assert float(np.linalg.norm(emb)) == pytest.approx(1.0, abs=1e-6)
    assert info["n_frames"] == 2
    assert info["clips"] == ["a", "b"]


def test_construir_vacio():
    from motor.scripts.stream_bench.build_gallery import construir

    emb, info = construir([], keep=5)
    assert emb is None and info["n_frames"] == 0
