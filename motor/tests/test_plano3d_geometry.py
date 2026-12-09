"""Tests de la geometría del plano 3D (motor/core/plano3d_geometry.py).

Puros: solo `math`, sin OpenCV ni BD. Ejecutar:
    python3 -m pytest motor/tests/test_plano3d_geometry.py -q
"""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_geometry as geo  # noqa: E402


def test_fit_plan_affine_escala():
    pairs = [
        {"px": [0, 0], "world": [0, 0]},
        {"px": [100, 0], "world": [2.0, 0]},
        {"px": [0, 100], "world": [0, 3.0]},
        {"px": [100, 100], "world": [2.0, 3.0]},
    ]
    af = geo.fit_plan_affine(pairs)
    assert abs(af["sx"] - 0.02) < 1e-6
    assert abs(af["sz"] - 0.03) < 1e-6
    assert abs(af["tx"]) < 1e-6 and abs(af["tz"]) < 1e-6
    x, z = geo.apply_plan_affine(af, 50, 50)
    assert abs(x - 1.0) < 1e-6 and abs(z - 1.5) < 1e-6


def test_fit_plan_affine_traslacion():
    pairs = [{"px": [10, 10], "world": [5, 7]}]
    af = geo.fit_plan_affine(pairs)
    assert abs(af["tx"] - (5 - 10)) < 1e-9
    assert abs(af["tz"] - (7 - 10)) < 1e-9


def test_fit_plan_affine_vacio():
    assert geo.fit_plan_affine([]) == {"sx": 1.0, "tx": 0.0, "sz": 1.0, "tz": 0.0}


def test_estimate_pitch_mira_al_suelo():
    cam = {"alto": 2.5, "alcance": 5.0}
    p = geo.estimate_pitch(cam, 0.0)
    # altura/alcance = 0.5 => atan ~ 26.6 grados.
    assert abs(p - math.degrees(math.atan2(2.5, 5.0))) < 1e-6
    assert 20 < p < 35


def test_pixel_to_floor_centro_mira_al_frente():
    cam = {"x": 1.0, "z": 2.0, "alto": 2.5, "rumbo": 0, "alcance": 6}
    # Centro de la imagen, cámara inclinada al suelo: cae delante en +x.
    x, z, conf = geo.pixel_to_floor(cam, geo.CANVAS_W / 2, geo.CANVAS_H / 2,
                                    pitch_deg=26.6, fov_h=70, fov_v=45, cota=0)
    assert x > 1.5
    assert abs(z - 2.0) < 0.6
    assert conf > 0.5


def test_pixel_to_floor_sin_corte_recorta_alcance():
    cam = {"x": 0, "z": 0, "alto": 2.5, "rumbo": 0, "alcance": 4}
    # Mirando hacia arriba (pitch muy negativo) no corta el suelo.
    x, z, conf = geo.pixel_to_floor(cam, geo.CANVAS_W / 2, geo.CANVAS_H / 2,
                                    pitch_deg=-70, fov_h=70, fov_v=45, cota=0)
    assert conf <= 0.35
    assert math.hypot(x, z) <= 4.0 + 1.0


def test_proponer_linea_con_plano2d_es_fiable():
    linea = {"linea_id": 7, "camara_id": 3, "plano_id": 11,
             "plano_x1": 0, "plano_y1": 0, "plano_x2": 100, "plano_y2": 0,
             "img_x1": 10, "img_y1": 10, "img_x2": 200, "img_y2": 10}
    cam = {"planta_id": 2, "x": 0, "z": 0, "alto": 2.4, "rumbo": 0, "fov": 68, "alcance": 8}
    af = {"sx": 0.02, "tx": 0.0, "sz": 0.02, "tz": 0.0}
    p = geo.proponer_linea(linea, cam, {}, 0.0, af)
    assert p["origen"] == "plano2d"
    assert p["estado"] == "sin_verificar"
    assert p["confianza"] >= 0.8
    assert abs(p["ax"] - 0.0) < 1e-6 and abs(p["bx"] - 2.0) < 1e-6


def test_proponer_linea_sin_camara_omite():
    linea = {"linea_id": 9, "camara_id": 5, "img_x1": 1, "img_y1": 1,
             "img_x2": 2, "img_y2": 2}
    p = geo.proponer_linea(linea, None, {}, 0.0, None)
    assert p.get("omitida") is True


def test_proponer_linea_proyeccion_camara():
    linea = {"linea_id": 8, "camara_id": 1, "img_x1": 100, "img_y1": 400,
             "img_x2": 600, "img_y2": 400}
    cam = {"planta_id": 1, "x": 0, "z": 0, "alto": 2.5, "rumbo": 0,
           "fov": 70, "alcance": 8}
    p = geo.proponer_linea(linea, cam, {"pitch": 25, "fov_h": 70, "fov_v": 45}, 0.0, None)
    assert p.get("omitida") is None
    assert p["origen"] == "auto"
    assert p["estado"] in ("pendiente", "sin_verificar")


def test_procesar_estructura():
    payload = {
        "maqueta": {"escala_px_m": 0.02},
        "camaras": {"1": {"planta_id": 1, "cota": 0, "x": 1, "z": 1, "alto": 2.4,
                          "rumbo": 0, "fov": 68, "alcance": 6, "plano_px": [50, 50]}},
        "calib": {},
        "lineas": [{"linea_id": 1, "camara_id": 1, "img_x1": 100, "img_y1": 300,
                    "img_x2": 400, "img_y2": 300}],
    }
    res = geo.procesar(payload)
    assert res.get("ok") is not True  # procesar no añade la clave ok; lo hace main()
    assert "lineas" in res and len(res["lineas"]) == 1
    assert "plan_affine" in res
