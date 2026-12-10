"""Tests de la geometría del plano 3D v2 (motor/core/plano3d_geometry.py).

Puros: solo `math`. Ejecutar:
    python3 -m pytest motor/tests/test_plano3d_geometry.py -q
"""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_geometry as geo  # noqa: E402


def test_solve_linear():
    sol = geo.solve_linear([[2, 1], [1, 3]], [3, 5])
    assert sol is not None
    assert abs(sol[0] - 0.8) < 1e-9 and abs(sol[1] - 1.4) < 1e-9


def test_fit_plan_affine_completa():
    # Afro con rotación + escala + traslación.
    ang = math.radians(20)
    s = 0.02
    a, b = s * math.cos(ang), -s * math.sin(ang)
    d, e = s * math.sin(ang), s * math.cos(ang)
    c, f = 1.0, -2.0
    pairs = []
    for px, py in [(0, 0), (200, 0), (0, 150), (200, 150), (100, 75)]:
        pairs.append({"px": [px, py], "world": [a * px + b * py + c, d * px + e * py + f]})
    af = geo.fit_plan_affine(pairs)
    x, z = geo.apply_plan_affine(af, 100, 75)
    assert abs(x - (a * 100 + b * 75 + c)) < 1e-4
    assert abs(z - (d * 100 + e * 75 + f)) < 1e-4


def test_canvas_to_plan_scale():
    sx, sy = geo.canvas_to_plan_scale({"ancho": 1500, "alto": 1124})
    assert abs(sx - 2.0) < 1e-9
    assert abs(sy - 2.0) < 1e-9


def test_cam_mount_height_cota_mas_alto():
    cam = {"alto": 2.45}
    assert abs(geo.cam_mount_height(cam, 3.0) - 5.45) < 1e-9
    assert abs(geo.cam_mount_height(cam, 0.0) - 2.45) < 1e-9


def test_estimate_pitch():
    cam = {"alto": 2.5, "alcance": 5.0}
    p = geo.estimate_pitch(cam, 0.0)
    assert abs(p - math.degrees(math.atan2(2.5, 5.0))) < 1e-6


def test_pixel_to_floor_centro_bajo_camara_techo():
    # Cámara en planta 1 (cota 3, alto 2.45 => 5.45) apuntando al suelo.
    cam = {"x": 1.0, "z": 2.0, "alto": 2.45, "rumbo": 0, "alcance": 6}
    x, z, conf = geo.pixel_to_floor(cam, geo.CANVAS_W / 2, geo.CANVAS_H / 2,
                                    pitch_deg=30, fov_h=70, fov_v=45, cota=3.0)
    assert x > 1.5
    assert abs(z - 2.0) < 1.0
    assert conf >= 0.6


def test_calibrar_homografia_reproduce():
    H = [70.0, 5.0, 40.0, 10.0, -55.0, 20.0, 0.02, 0.01, 1.0]
    worlds = [(0, 0), (10, 0), (0, 8), (10, 8), (5, 4)]
    puntos = []
    for x, z in worlds:
        u, v = geo.apply_homography(H, x, z)
        puntos.append({"world": [x, z], "img": [u, v]})
    res = geo.calibrar_homografia(puntos)
    assert res is not None
    assert res["error"] < 1e-3
    # Inversa: imagen -> suelo.
    u, v = geo.apply_homography(H, 5, 4)
    back = geo.imagen_a_suelo(res["hi"], u, v)
    assert back is not None
    assert abs(back[0] - 5) < 1e-3 and abs(back[1] - 4) < 1e-3


def test_calibrar_homografia_pocos_puntos():
    assert geo.calibrar_homografia([{"world": [0, 0], "img": [0, 0]}]) is None


def test_punto_en_poligono_y_recorte():
    poly = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert geo.punto_en_poligono(5, 5, poly) is True
    assert geo.punto_en_poligono(15, 5, poly) is False
    out = geo.recortar_a_planta([[5, 5], [15, 5], [2, 2]], poly, [])
    assert out == [[5, 5], [2, 2]]


def test_proponer_linea_plano2d_escala_croquis():
    linea = {"linea_id": 1, "camara_id": 3, "plano_id": 9,
             "plano_x1": 100, "plano_y1": 100, "plano_x2": 200, "plano_y2": 100,
             "img_x1": 1, "img_y1": 1, "img_x2": 2, "img_y2": 2}
    cam = {"planta_id": 1, "x": 0, "z": 0, "alto": 2.4, "rumbo": 0, "fov": 70, "alcance": 6}
    planta = {"id": 1, "cota": 0, "contorno": [[0, 0], [50, 0], [50, 50], [0, 50]]}
    plano2d = {"ancho": 1500, "alto": 1124}  # escala 2x
    # Afinidad identidad (los px ya en metros para el test).
    af = {"a": 0.01, "b": 0, "c": 0, "d": 0, "e": 0.01, "f": 0}
    r = geo.proponer_linea(linea, cam, {}, 0.0, af, planta, plano2d)
    assert r.get("omitida") is not True
    assert r["origen"] == "plano2d"
    # 100*2*0.01 = 2.0 ; 200*2*0.01 = 4.0
    assert abs(r["ax"] - 2.0) < 1e-6 and abs(r["bx"] - 4.0) < 1e-6


def test_proponer_linea_homografia_calibrada():
    H = [70.0, 5.0, 40.0, 10.0, -55.0, 20.0, 0.02, 0.01, 1.0]
    u1, v1 = geo.apply_homography(H, 2, 3)
    u2, v2 = geo.apply_homography(H, 6, 3)
    linea = {"linea_id": 2, "camara_id": 5,
             "img_x1": u1, "img_y1": v1, "img_x2": u2, "img_y2": v2,
             "plano_id": None}
    cam = {"planta_id": 1, "x": 0, "z": 0, "alto": 2.4, "rumbo": 0, "fov": 70, "alcance": 6}
    planta = {"id": 1, "cota": 0, "contorno": [[0, 0], [50, 0], [50, 50], [0, 50]]}
    calib = {"homografia": H}
    r = geo.proponer_linea(linea, cam, calib, 0.0, None, planta, None)
    assert r.get("omitida") is not True
    assert r["origen"] == "calibrada"
    assert abs(r["ax"] - 2) < 0.05 and abs(r["bx"] - 6) < 0.05


def test_proponer_linea_sin_camara_omite():
    linea = {"linea_id": 9, "camara_id": 5, "img_x1": 1, "img_y1": 1, "img_x2": 2, "img_y2": 2}
    r = geo.proponer_linea(linea, None, {}, 0.0, None, {}, None)
    assert r.get("omitida") is True


def test_procesar_estructura():
    payload = {
        "maqueta": {"escala_px_m": 0.02, "plano2d": {"ancho": 1500, "alto": 1124},
                    "plantas": [{"id": 1, "cota": 0, "contorno": [[0, 0], [50, 0], [50, 50], [0, 50]]}]},
        "camaras": {"1": {"planta_id": 1, "cota": 0, "x": 1, "z": 1, "alto": 2.4,
                          "rumbo": 0, "fov": 68, "alcance": 6, "plano_px": [50, 50]}},
        "calib": {},
        "lineas": [{"linea_id": 1, "camara_id": 1, "img_x1": 100, "img_y1": 300,
                    "img_x2": 400, "img_y2": 300}],
    }
    res = geo.procesar(payload)
    assert "lineas" in res and len(res["lineas"]) == 1
    assert res["algoritmo_version"] == geo.ALGORITMO_VERSION


# --------------------------------------------------------------------------
# v3 — lente, aspecto real y capa de encaje (muros / puertas)
# --------------------------------------------------------------------------

def _planta_con_muro_y_puerta():
    return {
        "id": 1, "cota": 0,
        "contorno": [[0, 0], [20, 0], [20, 12], [0, 12]],
        "muros": [{"x1": 0, "z1": 6, "x2": 20, "z2": 6, "alto": 2.7, "grosor": 0.14}],
        "puertas": [{"x": 10, "z": 6, "ancho": 1.0, "eje": "x"}],
    }


def test_pixel_to_floor_borde_inferior_mas_cerca():
    cam = {"x": 10.0, "z": 0.0, "alto": 2.5, "rumbo": 90.0, "alcance": 8}
    abajo = geo.pixel_to_floor(cam, geo.CANVAS_W / 2, geo.CANVAS_H, 20, 70, 0, 0.0)
    medio = geo.pixel_to_floor(cam, geo.CANVAS_W / 2, geo.CANVAS_H / 2, 20, 70, 0, 0.0)
    # El borde inferior de la imagen cae más cerca de la cámara que el centro.
    assert abs(abajo[1]) < abs(medio[1])
    # Y el centro mira en la dirección del rumbo (+z).
    assert medio[1] > abajo[1] > 0


def test_pixel_to_floor_aspecto_real_cambia_el_vertical():
    cam = {"x": 10.0, "z": 0.0, "alto": 2.5, "rumbo": 90.0, "alcance": 8}
    # Píxel por debajo del centro: el rayo sí corta el suelo.
    cuatro_tres = geo.pixel_to_floor(cam, 100, 520, 20, 70, 0, 0.0)
    panoramico = geo.pixel_to_floor(dict(cam, aspecto=16 / 9), 100, 520, 20, 70, 0, 0.0)
    assert abs(cuatro_tres[1] - panoramico[1]) > 0.05


def test_encajar_linea_que_cubre_la_puerta():
    planta = _planta_con_muro_y_puerta()
    # Línea casi en el vano (10,6) con ancho 1.0 en eje x.
    puntos = [[9.25, 6.18], [10.75, 5.9]]
    out, info = geo.encajar_a_geometria(puntos, planta, tol=0.35)
    assert info["aplicado"] is True
    xs = sorted([out[0][0], out[-1][0]])
    assert abs(xs[0] - 9.5) < 1e-6 and abs(xs[1] - 10.5) < 1e-6
    for p in out:
        assert abs(p[1] - 6.0) < 1e-6


def test_encajar_linea_sobre_muro():
    planta = _planta_con_muro_y_puerta()
    puntos = [[2.0, 6.12], [5.0, 5.87]]
    out, info = geo.encajar_a_geometria(puntos, planta, tol=0.35)
    assert info["aplicado"] is True
    for p in out:
        assert abs(p[1] - 6.0) < 1e-6
    assert abs(out[0][0] - 2.0) < 1e-6 and abs(out[-1][0] - 5.0) < 1e-6


def test_encajar_un_solo_extremo():
    planta = _planta_con_muro_y_puerta()
    puntos = [[1.0, 6.2], [8.0, 4.0]]   # el B está a 2 m del muro
    out, info = geo.encajar_a_geometria(puntos, planta, tol=0.35)
    assert info["aplicado"] is True
    assert abs(out[0][1] - 6.0) < 1e-6
    assert abs(out[-1][1] - 4.0) < 1e-6 and abs(out[-1][0] - 8.0) < 1e-6


def test_encajar_fuera_de_tolerancia_no_cambia():
    planta = _planta_con_muro_y_puerta()
    puntos = [[1.0, 4.0], [8.0, 4.0]]
    out, info = geo.encajar_a_geometria(puntos, planta, tol=0.35)
    assert info["aplicado"] is False
    assert out == puntos


def test_encajar_planta_sin_geometria():
    out, info = geo.encajar_a_geometria([[1, 1], [2, 2]], {"contorno": []}, tol=1.0)
    assert info["aplicado"] is False
    assert out == [[1, 1], [2, 2]]


def test_procesar_aplica_encaje_y_version():
    payload = {
        "snap": {"activo": True, "tol": 0.5},
        "maqueta": {"plano2d": {"ancho": 1500, "alto": 1124},
                    "plantas": [_planta_con_muro_y_puerta()]},
        "camaras": {"1": {"planta_id": 1, "cota": 0, "x": 10.0, "z": 0.0, "alto": 2.5,
                          "rumbo": 90, "fov": 70, "alcance": 8, "plano_px": [0, 0]}},
        "calib": {},
        "lineas": [{"linea_id": 1, "camara_id": 1,
                    "img_x1": 369, "img_y1": 400, "img_x2": 381, "img_y2": 400}],
    }
    res = geo.procesar(payload)
    assert res["algoritmo_version"] == 3
    linea = res["lineas"][0]
    assert "snap" in linea
    # Con la pose por defecto la línea cae lejos del muro: no se fuerza nada.
    if linea["snap"]["aplicado"]:
        assert "puntos_originales" in linea


def test_snap_desactivado():
    payload = {
        "snap": {"activo": False},
        "maqueta": {"plantas": [_planta_con_muro_y_puerta()]},
        "camaras": {"1": {"planta_id": 1, "cota": 0, "x": 10.0, "z": 0.0, "alto": 2.5,
                          "rumbo": 90, "fov": 70, "alcance": 8}},
        "calib": {},
        "lineas": [{"linea_id": 1, "camara_id": 1,
                    "img_x1": 369, "img_y1": 400, "img_x2": 381, "img_y2": 400}],
    }
    res = geo.procesar(payload)
    assert res["lineas"][0]["snap"]["aplicado"] is False
