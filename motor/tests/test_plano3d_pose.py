"""Tests de la pose de cámara del plano 3D (motor/core/plano3d_pose.py)."""

import math
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_geometry as geo  # noqa: E402
from motor.core import plano3d_pose as P  # noqa: E402


def _cam(**kw):
    base = {"x": 4.0, "z": 3.0, "alto": 2.4, "rumbo": 35.0, "fov": 70.0,
            "pitch": 18.0, "roll": 0.0, "lente": "rectilinea", "aspecto": 16 / 9}
    base.update(kw)
    return base


def test_cam_dir_igual_que_geometry():
    for yaw in (0, 35, 190, 271):
        for az, el in ((0, 0), (0.3, -0.2), (-0.7, 0.15), (1.0, -0.6)):
            a = P.cam_dir(yaw, az, el)
            b = geo._cam_dir(yaw, az, el)
            for i in range(3):
                assert abs(a[i] - b[i]) < 1e-12


def test_direccion_a_angulos_es_la_inversa():
    for yaw in (0, 35, 190):
        for az, el in ((0, 0), (0.4, -0.3), (-0.9, 0.2)):
            d = P.cam_dir(yaw, az, el)
            az2, el2 = P.direccion_a_angulos(d, yaw)
            assert abs(az - az2) < 1e-9 and abs(el - el2) < 1e-9


@pytest.mark.parametrize("lente_nombre", ["rectilinea", "gran_angular", "ojo_de_pez"])
def test_pixel_punto_ida_y_vuelta(lente_nombre):
    cam = _cam(lente=lente_nombre, k1=-0.2, k2=0.05)
    fov = 70.0 if lente_nombre == "rectilinea" else 100.0
    cam["fov"] = fov
    for u in (0.15, 0.4, 0.62, 0.9):
        for v in (0.2, 0.5, 0.85):
            d = P.rayo_de_pixel(cam, u, v, 0.0, fov_h=fov,
                                lente_nombre=lente_nombre)
            # Punto a 5 m en la dirección del rayo, proyectado de vuelta.
            ox, oy, oz = P.origen_de(cam, 0.0)
            p = (ox + d[0] * 5, oy + d[1] * 5, oz + d[2] * 5)
            r = P.pixel_de_punto(cam, p, 0.0, fov_h=fov, lente_nombre=lente_nombre)
            assert r is not None
            w, h = P.CANVAS_W, P.CANVAS_H
            assert abs(r[0] / w - u) < 1e-6 and abs(r[1] / h - v) < 1e-6, (u, v, r)


def test_roll_ida_y_vuelta():
    cam = _cam(roll=7.0)
    d = P.rayo_de_pixel(cam, 0.3, 0.7, 0.0)
    ox, oy, oz = P.origen_de(cam, 0.0)
    p = (ox + d[0] * 4, oy + d[1] * 4, oz + d[2] * 4)
    r = P.pixel_de_punto(cam, p, 0.0)
    assert abs(r[0] / P.CANVAS_W - 0.3) < 1e-6
    assert abs(r[1] / P.CANVAS_H - 0.7) < 1e-6


def test_suelo_de_pixel_coherente_con_geometry():
    cam = _cam()
    x, z = P.suelo_de_pixel(cam, 0.5, 0.62, 0.0)
    gx, gz, _ = geo.pixel_to_floor(
        cam, 0.5 * geo.CANVAS_W, 0.62 * geo.CANVAS_H,
        cam["pitch"], cam["fov"], 0.0, 0.0)
    assert abs(x - gx) < 1e-6 and abs(z - gz) < 1e-6


def test_punto_detras_devuelve_none():
    cam = _cam(rumbo=0.0)
    # Punto justo detrás de la cámara (rumbo 0 = +x).
    assert P.pixel_de_punto(cam, (-5.0, 2.0, 3.0), 0.0) is None
