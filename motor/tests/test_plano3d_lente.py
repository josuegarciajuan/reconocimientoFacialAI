"""Tests del modelo de lente del plano 3D (motor/core/plano3d_lente.py).

Puros: solo `math`. Ejecutar:
    python3 -m pytest motor/tests/test_plano3d_lente.py -q
"""

import math
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_lente as L  # noqa: E402

LENTES = ["rectilinea", "gran_angular", "ojo_de_pez", "equisolida"]


def test_normaliza_lente_alias():
    assert L.normaliza_lente("Fisheye") == "ojo_de_pez"
    assert L.normaliza_lente("gran angular") == "gran_angular"
    assert L.normaliza_lente("equisolida") == "equisolida"
    assert L.normaliza_lente(None) == "rectilinea"
    assert L.normaliza_lente("loquesea") == "rectilinea"


def test_rectilinea_centro_y_extremos():
    # Centro: rayo por el eje óptico.
    az, el = L.pixel_a_angulos(0.5, 0.5, 70.0, 1.0, "rectilinea")
    assert abs(az) < 1e-12 and abs(el) < 1e-12
    # Borde derecho con aspecto 1: az = fov/2.
    az, el = L.pixel_a_angulos(1.0, 0.5, 70.0, 1.0, "rectilinea")
    assert abs(az - math.radians(35.0)) < 1e-9
    assert abs(el) < 1e-12
    # Borde inferior: el = -fov_v/2 (negativo porque mira hacia abajo).
    az, el = L.pixel_a_angulos(0.5, 1.0, 70.0, 4.0 / 3.0, "rectilinea")
    assert abs(el + math.radians(L.fov_vertical(70.0, 4.0 / 3.0)) / 2.0) < 1e-6


def test_rectilinea_equivalente_al_calculo_historico():
    # El camino antiguo: az = atan(u*2*tan(h/2)), el = -atan(v*2*tan(v/2)).
    u, v = 0.31, 0.72
    fov_h, fov_v = 68.0, 43.0
    aspect = math.tan(math.radians(fov_h) / 2) / math.tan(math.radians(fov_v) / 2)
    x = (2 * u - 1) * math.tan(math.radians(fov_h) / 2)
    y = (2 * v - 1) * math.tan(math.radians(fov_v) / 2)
    az, el = L.pixel_a_angulos(u, v, fov_h, aspect, "rectilinea")
    assert abs(az - math.atan(x)) < 1e-9
    # Elevación verdadera del rayo (no la aproximación atan(y)), positiva arriba.
    assert abs(el + math.atan2(y, math.hypot(x, 1.0))) < 1e-9


@pytest.mark.parametrize("lente", LENTES)
def test_ida_y_vuelta(lente):
    fov = {"rectilinea": 65.0, "gran_angular": 95.0,
           "ojo_de_pez": 150.0, "equisolida": 150.0}[lente]
    aspect = 16.0 / 9.0
    for u in (0.1, 0.3, 0.5, 0.77, 0.95):
        for v in (0.1, 0.42, 0.5, 0.8):
            az, el = L.pixel_a_angulos(u, v, fov, aspect, lente, -0.25, 0.08)
            u2, v2 = L.angulos_a_pixel(az, el, fov, aspect, lente, -0.25, 0.08)
            assert abs(u - u2) < 1e-6 and abs(v - v2) < 1e-6, (lente, u, v, u2, v2)


def test_gran_angular_sin_k_es_rectilinea():
    for u, v in ((0.2, 0.3), (0.8, 0.65), (0.5, 0.9)):
        a = L.pixel_a_angulos(u, v, 80.0, 1.5, "rectilinea")
        b = L.pixel_a_angulos(u, v, 80.0, 1.5, "gran_angular", 0.0, 0.0)
        assert abs(a[0] - b[0]) < 1e-12 and abs(a[1] - b[1]) < 1e-12


def test_fisheye_radio_es_por_ancho():
    # En ojo de pez el borde horizontal es exactamente fov/2.
    az, el = L.pixel_a_angulos(1.0, 0.5, 150.0, 4.0 / 3.0, "ojo_de_pez")
    assert abs(az - math.radians(75.0)) < 1e-9
    assert abs(el) < 1e-9
    # Borde inferior (v=1) en ojo de pez: mira hacia abajo.
    az, el = L.pixel_a_angulos(0.5, 1.0, 150.0, 4.0 / 3.0, "ojo_de_pez")
    assert el < -0.1


def test_fov_vertical():
    assert abs(L.fov_vertical(70.0, 4.0 / 3.0) - 55.41) < 0.02
    assert abs(L.fov_vertical(90.0, 1.0) - 90.0) < 1e-9


def test_aspecto_de_prioriza_fotograma():
    assert abs(L.aspecto_de((750, 562), (1920, 1080)) - 16 / 9) < 1e-9
    assert abs(L.aspecto_de((1920, 1080), None) - 16 / 9) < 1e-9
    assert abs(L.aspecto_de(None, None) - 750 / 562) < 1e-9
