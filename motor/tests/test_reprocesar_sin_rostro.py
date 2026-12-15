"""Tests del reproceso multiframe/ROI de evidencias sin_rostro (spec 34)."""
from __future__ import annotations

import json
import os

import numpy as np

from motor.audit import reprocesar_sin_rostro as rs


def _sidecar(dirpath, nombre, *, foto_id, cam="17", ts=1700000000.0,
             body_bbox=(0.2, 0.2, 0.5, 0.8), clave="g1:evt"):
    os.makedirs(dirpath, exist_ok=True)
    side = {
        "clave": clave, "estado": "sin_rostro", "person": None,
        "foto_id": foto_id, "camera_id": cam, "ts": ts,
        "body_bbox": list(body_bbox),
    }
    path = os.path.join(dirpath, nombre)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(side, fh)
    return path


def _evidencia(ruta, local, cam, foto_id, w=320, h=240):
    d = os.path.join(ruta, "motor", "photo_evidence", str(local), str(cam))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{foto_id}.jpg")
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = 128
    import cv2
    cv2.imwrite(p, img)
    return p


def test_listar_evidencias_solo_sin_rostro_y_ventana(tmp_path):
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    _sidecar(str(base), "a.json", foto_id="f1", ts=5000.0, clave="g1:a")
    _sidecar(str(base), "b.json", foto_id="f2", ts=1000.0, clave="g1:b")
    _sidecar(str(base), "c.json", foto_id="f3", ts=5000.0, clave="g1:c")
    # cambiar estado de c a asignado
    with open(base / "c.json", encoding="utf-8") as fh:
        d = json.load(fh)
    d["estado"] = "asignado"
    (base / "c.json").write_text(json.dumps(d), encoding="utf-8")

    ev = rs.listar_evidencias(str(tmp_path), "1", since=4000, until=6000)
    assert [e["foto_id"] for e in ev] == ["f1"]


def test_recortar_region_con_bbox_y_sin_bbox():
    img = np.zeros((200, 400, 3), dtype=np.uint8)
    crop = rs.recortar_region(img, (0.25, 0.25, 0.75, 0.75), min_side=0)
    assert crop.shape[0] < img.shape[0] and crop.shape[1] < img.shape[1]
    assert rs.recortar_region(img, None, min_side=0) is img
    assert rs.recortar_region(img, (0.5, 0.5, 0.5, 0.5), min_side=0) is img


def test_reproceso_guarda_cara_y_es_idempotente(tmp_path):
    ruta = str(tmp_path)
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    _sidecar(str(base), "a.json", foto_id="f1", ts=5000.0, clave="g1:a")
    _evidencia(ruta, "1", "17", "f1")

    class Face:
        embedding = np.array([1.0, 0.0, 0.0])

    llamadas = {"analyze": 0, "guardar": 0}

    def analyze(img, det_size, min_score):
        llamadas["analyze"] += 1
        return [Face()]

    def guardar(*a, **kw):
        llamadas["guardar"] += 1
        return "saved"

    rep = rs.reprocesar(ruta, "1", since=4000, until=6000,
                        analyze_fn=analyze, guardar_fn=guardar,
                        estado_path="motor/logs/estado.json")
    assert rep["evidencias"] == 1 and rep["atendidas"] == 1
    assert rep["con_caras"] == 1 and rep["guardadas"] == 1
    assert llamadas == {"analyze": 1, "guardar": 1}

    # Segunda pasada: ya está en el estado -> no se repite.
    rep2 = rs.reprocesar(ruta, "1", since=4000, until=6000,
                         analyze_fn=analyze, guardar_fn=guardar,
                         estado_path="motor/logs/estado.json")
    assert rep2["atendidas"] == 0 and rep2["omitidas"] == 1
    assert llamadas["analyze"] == 1


def test_sin_cara_no_guarda(tmp_path):
    ruta = str(tmp_path)
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    _sidecar(str(base), "a.json", foto_id="f1", ts=5000.0, clave="g1:a")
    _evidencia(ruta, "1", "17", "f1")
    guardadas = []

    rep = rs.reprocesar(ruta, "1", since=4000, until=6000,
                        analyze_fn=lambda img, d, s: [],
                        guardar_fn=lambda *a, **k: guardadas.append(a) or "saved")
    assert rep["con_caras"] == 0 and rep["guardadas"] == 0
    assert guardadas == []


def test_dry_run_no_guarda_cara_ni_estado(tmp_path):
    ruta = str(tmp_path)
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    _sidecar(str(base), "a.json", foto_id="f1", ts=5000.0, clave="g1:a")
    _evidencia(ruta, "1", "17", "f1")
    guardadas = []

    rep = rs.reprocesar(ruta, "1", since=4000, until=6000,
                        analyze_fn=lambda img, d, s: [object()],
                        guardar_fn=lambda *a, **k: guardadas.append(a) or "saved",
                        dry_run=True, estado_path="motor/logs/estado.json")
    assert rep["con_caras"] == 1 and rep["guardadas"] == 0
    assert guardadas == []
    assert not (tmp_path / "motor" / "logs" / "estado.json").exists()


def test_sidecar_archivado_usa_fotos_originales(tmp_path):
    ruta = str(tmp_path)
    d = tmp_path / "motor" / "avist_sidecar" / "1"
    d.mkdir(parents=True)
    side = {"clave": "g1:arch", "estado": "sin_rostro", "person": None,
            "foto_id": "abc123", "camera_id": "17", "ts": 5000.0,
            "body_bbox": [0.1, 0.1, 0.4, 0.6]}
    (d / "9001.json").write_text(json.dumps(side), encoding="utf-8")
    orig = tmp_path / "admin" / "fotos_originales"
    orig.mkdir(parents=True)
    import cv2
    cv2.imwrite(str(orig / "9001.jpg"), np.full((240, 320, 3), 128, np.uint8))

    ev = rs.listar_evidencias(ruta, "1", since=4000, until=6000)
    assert len(ev) == 1 and ev[0]["_foto_db_id"] == 9001

    class Face:
        embedding = np.array([1.0, 0.0, 0.0])

    rep = rs.reprocesar(ruta, "1", since=4000, until=6000,
                        analyze_fn=lambda img, d, s: [Face()],
                        guardar_fn=lambda *a, **k: "saved")
    assert rep["atendidas"] == 1 and rep["con_caras"] == 1


def test_sin_evidencia_se_marca_en_estado(tmp_path):
    ruta = str(tmp_path)
    base = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    _sidecar(str(base), "a.json", foto_id="f1", ts=5000.0, clave="g1:a")
    rep = rs.reprocesar(ruta, "1", since=4000, until=6000,
                        analyze_fn=lambda img, d, s: [],
                        guardar_fn=lambda *a, **k: "saved",
                        estado_path="motor/logs/estado.json")
    assert rep["atendidas"] == 1 and rep["detalle"][0]["resultado"] == "sin_evidencia"
    estado = json.loads((tmp_path / "motor" / "logs" / "estado.json").read_text())
    assert estado["evidencias"]["g1:a"]["resultado"] == "sin_evidencia"
