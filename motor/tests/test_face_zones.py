"""Tests del modelo de zonas de caras — motor/tests/test_face_zones.py.

Puro: sin cámara, sin OpenCV, sin modelos. Cubre celdas/zonas desde puntos
sintéticos (una y dos zonas), cobertura del 98 %, margen y clamp, ampliación
por bandas, ``ready`` (nº de caras y horas), serialización ida/vuelta y
reset/merge.
"""
from __future__ import annotations

import json
import random

from motor.core.face_zones import FaceZoneModel


def _modelo(**kw) -> FaceZoneModel:
    base = dict(grid_w=8, grid_h=6, min_faces=50, min_hours=3, max_zonas=3)
    base.update(kw)
    return FaceZoneModel(camera_id="17", **base)


def _cubre(zonas, cx, cy) -> bool:
    return any(z[0] <= cx <= z[2] and z[1] <= cy <= z[3] for z in zonas)


# ------------------------------------------------------------------- celdas

def test_add_face_incrementa_celda_y_contadores():
    m = _modelo()
    m.add_face(0.5, 0.5, 0.05, hora=8)
    m.add_face(0.5, 0.5, 0.07, hora=9)
    assert m.n_faces == 2
    d = m.to_dict()
    assert d["cells"] == [[3, 4, 2, 0.12]]   # fila 3, col 4 (rejilla 8x6)
    assert m.hours == {8: 1, 9: 1}


def test_add_face_tolera_fuera_de_rango():
    m = _modelo()
    m.add_face(-1.0, 2.0, -0.5, hora=8)       # clamp: esquina 0,0 y lado 0
    m.add_face(float("nan"), 0.5, 0.1)        # NaN -> ignorado
    m.add_face(0.5, 0.5, 0.1, hora=99)
    assert m.n_faces == 2
    assert all(0.0 <= z[0] <= 1.0 and 0.0 <= z[3] <= 1.0 for z in m.zones())
    assert 3 in m.hours                        # 99 % 24


# -------------------------------------------------------------------- zonas

def test_una_zona_desde_puntos_sinteticos():
    m = _modelo()
    random.seed(1)
    for _ in range(200):
        cx = 0.45 + 0.10 * random.random()
        cy = 0.45 + 0.10 * random.random()
        m.add_face(cx, cy, 0.05, hora=8 + _ % 3)
    zonas = m.zones()
    assert len(zonas) == 1
    assert _cubre(zonas, 0.50, 0.50)
    assert zonas == m.zones()                  # determinista


def test_dos_zonas_separadas():
    m = _modelo(max_zonas=3)
    for _ in range(100):
        m.add_face(0.12, 0.20, 0.05, hora=8)
        m.add_face(0.85, 0.80, 0.05, hora=9)
    zonas = m.zones()
    assert len(zonas) == 2
    assert any(z[0] <= 0.12 <= z[2] and z[1] <= 0.20 <= z[3] for z in zonas)
    assert any(z[0] <= 0.85 <= z[2] and z[1] <= 0.80 <= z[3] for z in zonas)
    assert not any(_cubre([z], 0.12, 0.20) and _cubre([z], 0.85, 0.80)
                   for z in zonas)


def test_max_zonas_fusiona_sin_perder_cobertura():
    m = _modelo(max_zonas=1)
    for _ in range(100):
        m.add_face(0.12, 0.20, 0.05, hora=8)
        m.add_face(0.85, 0.80, 0.05, hora=9)
    zonas = m.zones()
    assert len(zonas) == 1
    assert _cubre(zonas, 0.12, 0.20)
    assert _cubre(zonas, 0.85, 0.80)


def test_cobertura_98_por_ciento_descarta_la_cola():
    m = _modelo(max_zonas=3)
    # 980 caras en la zona A y 20 en la B: el 98 % de la masa = 980, que se
    # agota SOLO con A -> B (muy lejos) no debe entrar en las zonas.
    for i in range(980):
        m.add_face(0.10 + 0.01 * (i % 3), 0.20 + 0.01 * (i % 3), 0.05, hora=8)
    for _ in range(20):
        m.add_face(0.95, 0.95, 0.05, hora=9)
    zonas = m.zones()
    assert _cubre(zonas, 0.11, 0.21)
    assert not _cubre(zonas, 0.95, 0.95)


def test_margen_y_clamp_en_esquina():
    m = _modelo()
    for _ in range(100):
        m.add_face(0.0, 0.0, 0.05, hora=8)
    (z,) = m.zones()
    assert z[0] == 0.0 and z[1] == 0.0        # clamp a 0
    assert 0.0 < z[2] <= 1.0 and 0.0 < z[3] <= 1.0


# ------------------------------------------------------------ ampliación

def test_upscale_for_por_bandas():
    m = _modelo(upscale_max=2.5, target_side_px=64.0)
    # Banda superior (fila 0): caras pequeñas; banda inferior (fila 5): grandes.
    for _ in range(60):
        m.add_face(0.5, 0.03, 0.02, hora=8)
        m.add_face(0.5, 0.95, 0.08, hora=9)
    top = (0.0, 0.0, 1.0, 1.0 / 6.0)
    bottom = (0.0, 5.0 / 6.0, 1.0, 1.0)
    # 0.02 * 1000 px = 20 px -> 64/20 = 3.2 -> clamp 2.5
    assert abs(m.upscale_for(top, frame_w=1000.0) - 2.5) < 1e-6
    # 0.08 * 1000 px = 80 px -> 0.8 -> clamp inferior 1.0
    assert abs(m.upscale_for(bottom, frame_w=1000.0) - 1.0) < 1e-6
    # Sin datos de banda -> neutro
    assert abs(m.upscale_for((0.0, 0.4, 1.0, 0.5), frame_w=1000.0) - 1.0) < 1e-6


def test_median_side_px_sin_datos():
    m = _modelo()
    assert m.median_side_px((0.0, 0.0, 1.0, 1.0), 1920.0) is None
    assert m.upscale_for((0, 0, 1, 1), frame_w=1920.0) == 1.0


# -------------------------------------------------------------------- ready

def test_ready_exige_caras_y_horas():
    m = _modelo(min_faces=50, min_hours=3)
    for _ in range(60):
        m.add_face(0.5, 0.5, 0.05, hora=8)
        m.add_face(0.5, 0.5, 0.05, hora=9)     # solo 2 horas
    assert m.n_faces >= 50 and not m.ready
    for _ in range(5):
        m.add_face(0.5, 0.5, 0.05, hora=10)
    assert m.ready

    pocas = _modelo(min_faces=50, min_hours=1)
    for _ in range(10):
        pocas.add_face(0.5, 0.5, 0.05, hora=8)
    assert not pocas.ready


# --------------------------------------------------------- serialización

def test_serializacion_ida_y_vuelta():
    m = _modelo(max_zonas=2)
    for i in range(120):
        m.add_face(0.2 + 0.02 * (i % 4), 0.3, 0.02 + 0.0001 * i, hora=8 + i % 4)
    texto = json.dumps(m.to_dict())            # debe ser JSON puro
    otra = FaceZoneModel.from_dict(json.loads(texto))
    assert otra.n_faces == m.n_faces
    assert otra.hours == m.hours
    assert otra.grid_w == m.grid_w and otra.grid_h == m.grid_h
    assert otra.zones() == m.zones()
    assert otra.ready == m.ready
    assert otra.median_side_norm((0, 0.3, 1, 0.4)) == m.median_side_norm((0, 0.3, 1, 0.4))


def test_from_dict_tolera_vacios_e_incompletos():
    m = FaceZoneModel.from_dict({})
    assert m.n_faces == 0 and m.zones() == []
    m2 = FaceZoneModel.from_dict({"cells": [[99, 99, 1, 1.0], ["x"]],
                                  "bands": {}, "hours": {"x": 1}})
    assert m2.n_faces == 0


# --------------------------------------------------------------- reset/merge

def test_reset_vacia_el_modelo():
    m = _modelo()
    for _ in range(60):
        m.add_face(0.5, 0.5, 0.05, hora=8)
    m.reset()
    assert m.n_faces == 0 and m.zones() == [] and not m.ready
    assert m.hours == {}


def test_merge_suma_dos_procesos():
    a = _modelo()
    b = _modelo()
    a.add_face(0.2, 0.2, 0.02, hora=8)
    b.add_face(0.8, 0.8, 0.04, hora=9)
    a.merge(b)
    assert a.n_faces == 2
    assert a.hours.get(8) == 1 and a.hours.get(9) == 1
    d = a.to_dict()
    assert sum(c[2] for c in d["cells"]) == 2


def test_merge_rejillas_distintas_no_pierde_masa():
    a = _modelo(grid_w=8, grid_h=6)
    b = FaceZoneModel(camera_id="17", grid_w=4, grid_h=3)
    b.add_face(0.5, 0.5, 0.05, hora=8)
    a.merge(b)
    assert a.n_faces == 1
    assert sum(c[2] for c in a.to_dict()["cells"]) == 1
