"""Tests de alertas contextuales por cámara (spec 34)."""
from __future__ import annotations

import json
import os

from motor.audit import alertas_contextuales as ac


def _status(cams, broker=None):
    return {"cameras": cams, "broker": broker or {}}


def _ledger(cam, verdict, reason="", person="P1", n=1, ts=1000.0, sin=False):
    out = []
    for i in range(n):
        out.append({
            "camera_id": cam, "verdict": verdict, "reason": reason,
            "person": None if sin else person, "sin_rostro": sin,
            "ts": ts + i, "generation": "g1",
        })
    return out


def test_camara_sin_frames_alerta():
    st = _status([{"camera_id": "15", "frames": 0, "events": 0,
                   "frame_age_s": 300.0, "error": "read_timeout"}])
    rep = ac.evaluar(st, [], {"camaras": {}}, ventana_s=3600)
    codigos = {a["codigo"] for a in rep["alertas"]}
    assert "camara_sin_frames" in codigos


def test_camara_con_movimiento_normal_no_alerta_por_pocas_publicaciones():
    """Archivo (20) con actividad baja normal no debe alertar."""
    st = _status([{"camera_id": "20", "frames": 900, "events": 2,
                   "frame_age_s": 1.0, "reconnects": 0}])
    rep = ac.evaluar(st, _ledger("20", "match", n=1), {"camaras": {}},
                     ventana_s=3600)
    assert rep["alertas"] == []


def test_sin_publicaciones_solo_si_la_camara_suele_publicar():
    st = _status([{"camera_id": "15", "frames": 900, "events": 12,
                   "frame_age_s": 1.0}])
    base = {"camaras": {"15": {"pub_por_hora": 6.0}}}
    rep = ac.evaluar(st, [], base, ventana_s=3600)
    assert any(a["codigo"] == "sin_publicaciones" and a["camera_id"] == "15"
               for a in rep["alertas"])


def test_desartes_masivos_y_cara_pequena():
    st = _status([{"camera_id": "17", "frames": 900, "events": 10,
                   "frame_age_s": 1.0}])
    led = _ledger("17", "discard", reason="small_face", n=12, sin=True)
    rep = ac.evaluar(st, led, {"camaras": {}}, ventana_s=3600)
    codigos = {a["codigo"] for a in rep["alertas"]}
    assert "descartes_masivos" in codigos
    assert "cara_pequena" in codigos


def test_publicaciones_normales_no_son_descarte():
    st = _status([{"camera_id": "17", "frames": 900, "events": 10,
                   "frame_age_s": 1.0}])
    led = _ledger("17", "match", n=20)
    rep = ac.evaluar(st, led, {"camaras": {}}, ventana_s=3600)
    assert rep["alertas"] == []
    d = rep["camaras"][0]
    assert d["publicados"] == 20 and d["sin_rostro"] == 0


def test_backpressure_global():
    st = _status([], broker={"dropped_replaced": 80, "dropped_protected": 4})
    rep = ac.evaluar(st, [], {"camaras": {}}, ventana_s=3600)
    assert any(a["codigo"] == "cabecera_backpressure" and a["camera_id"] is None
               for a in rep["alertas"])


def test_base_ema_solo_con_ventana_suficiente():
    rep = {"camaras": [{"camera_id": "15", "decisiones": 5, "eventos": 5,
                         "pub_por_hora": 4.0}]}
    base = {"camaras": {}}
    assert ac.actualizar_base(base, rep, 600) == base
    nueva = ac.actualizar_base(base, rep, 3600)
    assert nueva["camaras"]["15"]["pub_por_hora"] == 4.0


def test_cli_escribe_salida_y_no_falla_sin_datos(tmp_path):
    ruta = tmp_path
    (ruta / "motor" / "logs").mkdir(parents=True)
    (ruta / "motor" / "logs" / "stream_status.json").write_text(
        json.dumps({"generation": "g1", "cameras": [], "broker": {}}),
        encoding="utf-8")
    rc = ac.main(["--ruta", str(ruta), "--local-id", "1", "--since", "-2h",
                  "--json"])
    assert rc == 0
    out = ruta / "motor" / "logs" / "alertas_contextuales.json"
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["alertas"] == []
