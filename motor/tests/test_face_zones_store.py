"""Tests del almacén de zonas de caras — motor/tests/test_face_zones_store.py.

Siempre con ``tmp_path``: NUNCA escribe en ``motor/calib`` real.
"""
from __future__ import annotations

import json
import os

from motor.core.face_zones import FaceZoneModel
from motor.core.face_zones_store import (
    cargar,
    clear_cache,
    guardar,
    reset,
    ruta_zonas,
)


def _modelo(n=60) -> FaceZoneModel:
    m = FaceZoneModel(camera_id="17", grid_w=8, grid_h=6)
    for i in range(n):
        m.add_face(0.5, 0.5, 0.05, hora=8 + i % 4)
    return m


def test_ruta_zonas_estructura(tmp_path):
    p = ruta_zonas(str(tmp_path), 1, "17")
    assert p == os.path.join(str(tmp_path), "motor", "calib", "face_zones",
                             "1", "17.json")


def test_guardar_y_cargar_ida_y_vuelta(tmp_path):
    clear_cache()
    m = _modelo()
    assert guardar(m, str(tmp_path), 1, "17") is True
    path = ruta_zonas(str(tmp_path), 1, "17")
    assert os.path.isfile(path)
    assert not os.path.exists(path + ".tmp")      # escritura atómica
    otra = cargar(str(tmp_path), 1, "17")
    assert otra.n_faces == m.n_faces
    assert otra.zones() == m.zones()


def test_cache_devuelve_misma_instancia(tmp_path):
    clear_cache()
    guardar(_modelo(), str(tmp_path), 1, "17")
    a = cargar(str(tmp_path), 1, "17")
    b = cargar(str(tmp_path), 1, "17")
    assert a is b                                   # caché por mtime/tamaño
    assert cargar(str(tmp_path), 1, "17", force=True) is not a


def test_cache_detecta_fichero_modificado(tmp_path):
    clear_cache()
    path = ruta_zonas(str(tmp_path), 1, "17")
    guardar(_modelo(10), str(tmp_path), 1, "17")
    a = cargar(str(tmp_path), 1, "17")
    # Reescribir el JSON con un modelo distinto y tocar el mtime.
    m2 = _modelo(30)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(m2.to_dict(), fh)
    os.utime(path, (os.path.getmtime(path) + 5, os.path.getmtime(path) + 5))
    b = cargar(str(tmp_path), 1, "17")
    assert b.n_faces == 30


def test_json_corrupto_devuelve_modelo_vacio(tmp_path):
    clear_cache()
    path = ruta_zonas(str(tmp_path), 1, "17")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{esto no es json")
    m = cargar(str(tmp_path), 1, "17")
    assert m.n_faces == 0 and m.zones() == []
    assert m.camera_id == "17"


def test_fichero_inexistente_devuelve_vacio(tmp_path):
    clear_cache()
    m = cargar(str(tmp_path), 9, "99")
    assert m.n_faces == 0 and m.zones() == []


def test_reset_borra_fichero_y_cache(tmp_path):
    clear_cache()
    guardar(_modelo(), str(tmp_path), 1, "17")
    assert cargar(str(tmp_path), 1, "17").n_faces > 0
    assert reset(str(tmp_path), 1, "17") is True
    assert not os.path.exists(ruta_zonas(str(tmp_path), 1, "17"))
    assert cargar(str(tmp_path), 1, "17").n_faces == 0
    assert reset(str(tmp_path), 1, "17") is False


def test_guardar_no_deja_basura_si_falla(tmp_path, monkeypatch):
    """Si el replace falla, el fichero bueno anterior queda intacto."""
    clear_cache()
    assert guardar(_modelo(10), str(tmp_path), 1, "17") is True
    bueno = open(ruta_zonas(str(tmp_path), 1, "17"), encoding="utf-8").read()

    import motor.core.face_zones_store as store

    def _boom(*_a, **_k):
        raise OSError("disco lleno")

    monkeypatch.setattr(store.os, "replace", _boom)
    assert guardar(_modelo(20), str(tmp_path), 1, "17") is False
    actual = open(ruta_zonas(str(tmp_path), 1, "17"), encoding="utf-8").read()
    assert actual == bueno
