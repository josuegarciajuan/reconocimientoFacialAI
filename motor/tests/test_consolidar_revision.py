"""Tests de la consolidación de la bandeja de revisión."""
from __future__ import annotations

import os

from motor.consolidar_revision import consolidar
from motor.revision import _aplicar_indice


def _crear(ruta, local, cam, nombre, mtime):
    d = os.path.join(ruta, "motor", "revision", local, cam)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, nombre)
    with open(p, "wb") as fh:
        fh.write(b"x" * 32)
    os.utime(p, (mtime, mtime))
    return p


def test_dry_run_no_escribe_indice(tmp_path):
    ruta = str(tmp_path)
    _crear(ruta, "1", "17", "a.jpg", 1000)
    _crear(ruta, "1", "17", "b.jpg", 1005)
    res = consolidar("1", ruta, window_s=20, apply=False)
    assert res["files"] == 2
    assert res["groups"] == 1
    assert not os.path.exists(os.path.join(ruta, "motor", "revision_index", "1.json"))


def test_aplicar_agrupa_por_camara_y_tiempo(tmp_path):
    ruta = str(tmp_path)
    _crear(ruta, "1", "17", "a.jpg", 1000)
    _crear(ruta, "1", "17", "b.jpg", 1005)
    _crear(ruta, "1", "17", "c.jpg", 1060)
    _crear(ruta, "1", "24", "d.jpg", 1002)
    res = consolidar("1", ruta, window_s=20, apply=True)
    assert res["files"] == 4
    assert res["groups"] == 3
    assert res["items"] == 3
    assert os.path.isfile(os.path.join(ruta, "motor", "revision_index", "1.json"))


def test_aplicar_indice_oculta_duplicados(tmp_path):
    ruta = str(tmp_path)
    _crear(ruta, "1", "17", "a.jpg", 1000)
    _crear(ruta, "1", "17", "b.jpg", 1005)
    consolidar("1", ruta, window_s=20, apply=True)
    items = [
        {"cam": "17", "file": "a.jpg", "rel": "1/17/a.jpg", "mtime": 1000, "size": 32},
        {"cam": "17", "file": "b.jpg", "rel": "1/17/b.jpg", "mtime": 1005, "size": 32},
    ]
    out = _aplicar_indice(ruta, "1", items)
    assert len(out) == 1
    assert "review_id" in out[0]
    assert out[0]["appearances"] == 2


def test_sin_indice_no_cambia(tmp_path):
    items = [{"cam": "17", "file": "a.jpg", "rel": "1/17/a.jpg", "mtime": 1, "size": 1}]
    assert _aplicar_indice(str(tmp_path), "1", items) == items
