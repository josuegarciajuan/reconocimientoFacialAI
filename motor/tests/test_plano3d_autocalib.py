"""Tests de la autoubicación de cámaras (motor/core/plano3d_autocalib.py).

Sintéticos: se renderiza el alambre de una planta con una pose conocida, se
perturba la pose inicial y se comprueba que el ajuste la recupera. Requiere
OpenCV; si no está, los tests que lo usan se saltan.

    python3 -m pytest motor/tests/test_plano3d_autocalib.py -q
"""

import math
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_autocalib as AC  # noqa: E402
from motor.core import plano3d_pose as P  # noqa: E402
from motor.core import plano3d_wireframe as W  # noqa: E402

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


PLANTA = {
    "id": 1, "cota": 0.0, "alto": 2.7,
    "contorno": [[0, 0], [9, 0], [9, 7], [0, 7]],
    "muros": [
        {"x1": 0, "z1": 0, "x2": 9, "z2": 0, "alto": 2.7},
        {"x1": 9, "z1": 0, "x2": 9, "z2": 7, "alto": 2.7},
        {"x1": 9, "z1": 7, "x2": 0, "z2": 7, "alto": 2.7},
        {"x1": 0, "z1": 7, "x2": 0, "z2": 0, "alto": 2.7},
        {"x1": 0, "z1": 4, "x2": 5, "z2": 4, "alto": 2.7},
        {"x1": 6.2, "z1": 4, "x2": 9, "z2": 4, "alto": 2.7},
    ],
    "puertas": [{"x": 5.6, "z": 4, "ancho": 1.2, "eje": "x"}],
    "mobiliario": [
        {"x": 2.5, "z": 2.0, "w": 1.6, "d": 0.8, "alto": 0.75, "giro": 0},
        {"x": 7.0, "z": 1.5, "w": 0.9, "d": 0.9, "alto": 1.4, "giro": 90},
    ],
}

POSE_REAL = {
    "x": 1.0, "z": 1.2, "alto": 2.5, "rumbo": 38.0, "pitch": 22.0,
    "roll": 0.0, "fov": 70.0, "lente": "rectilinea", "k1": 0.0, "k2": 0.0,
}


def _render(pose_real, tam=(720, 404), ruido=0.0):
    """Dibuja el alambre de la planta con esa pose en una imagen de bordes."""
    w, h = tam
    img = np.zeros((h, w), np.uint8)
    cam = AC.cam_de_pose(pose_real, w / float(h))
    poli = W.proyectar(W.aristas_de_planta(PLANTA), cam, PLANTA["cota"],
                       canvas=(float(w), float(h)), fov_h=cam["fov"],
                       lente_nombre=cam["lente"], tam=(float(w), float(h)))
    for pl in poli:
        pts = np.array([[int(round(x)), int(round(y))] for x, y, _ in pl["puntos"]], np.int32)
        if len(pts) >= 2:
            cv2.polylines(img, [pts], False, 255, 2, cv2.LINE_AA)
    if ruido > 0:
        rng = np.random.default_rng(7)
        img = np.clip(img.astype("float32") + rng.normal(0, ruido, img.shape), 0, 255).astype("uint8")
    return img


def _guardar(tmp_path, img, nombre="frame.png"):
    ruta = str(tmp_path / nombre)
    cv2.imwrite(ruta, img)
    return ruta


def _cam_perturbada():
    return {
        "x": POSE_REAL["x"] + 0.25, "z": POSE_REAL["z"] - 0.2,
        "alto": POSE_REAL["alto"] + 0.1, "rumbo": POSE_REAL["rumbo"] + 7.0,
        "pitch": POSE_REAL["pitch"] - 5.0, "fov": POSE_REAL["fov"] * 1.08,
        "lente": "rectilinea",
    }


def test_recupera_la_pose_sintetica(tmp_path):
    ruta = _guardar(tmp_path, _render(POSE_REAL))
    res = AC.autocalibrar(_cam_perturbada(), PLANTA, PLANTA["cota"], [ruta])
    assert res["ok"] is True
    pose = res["pose"]
    assert abs(pose["rumbo"] - POSE_REAL["rumbo"]) < 4.0, pose
    assert abs(pose["pitch"] - POSE_REAL["pitch"]) < 4.0, pose
    assert abs(pose["fov"] - POSE_REAL["fov"]) < 8.0, pose
    assert math.hypot(pose["x"] - POSE_REAL["x"], pose["z"] - POSE_REAL["z"]) < 0.7, pose
    assert res["residuo_px"] < 5.0
    assert res["cobertura"] > 0.4
    assert res["confianza"] > 0.4


def test_con_ruido_sigue_encajando(tmp_path):
    ruta = _guardar(tmp_path, _render(POSE_REAL, ruido=18.0))
    res = AC.autocalibrar(_cam_perturbada(), PLANTA, PLANTA["cota"], [ruta])
    assert res["ok"] is True
    assert abs(res["pose"]["rumbo"] - POSE_REAL["rumbo"]) < 6.0


def test_imagen_negra_no_inventa_pose(tmp_path):
    w, h = 720, 404
    ruta = _guardar(tmp_path, np.zeros((h, w), np.uint8))
    res = AC.autocalibrar(_cam_perturbada(), PLANTA, PLANTA["cota"], [ruta])
    assert res["ok"] is True
    assert res["confianza"] < 0.35
    assert res["cobertura"] < 0.2


def test_sin_fotogramas(tmp_path):
    res = AC.autocalibrar(_cam_perturbada(), PLANTA, PLANTA["cota"],
                          [str(tmp_path / "no_existe.jpg")])
    assert res["ok"] is False
    assert res["motivo"] == "sin_frames"


def test_preview_se_genera(tmp_path):
    frame = _guardar(tmp_path, _render(POSE_REAL))
    salida = str(tmp_path / "preview.jpg")
    ok = AC.dibujar_preview(frame, salida, PLANTA, PLANTA["cota"], POSE_REAL)
    assert ok is True
    assert os.path.getsize(salida) > 1000


def test_semilla_de_fuga_detecta_verticales():
    img = (np.zeros((400, 600), np.uint8))
    for x in (100, 200, 300, 400, 500):
        cv2.line(img, (x, 40), (x - 6, 360), 255, 2)
    segs = AC.segmentos_de(img)
    assert len(segs) >= 3
    sem = AC.semilla_de_fuga(segs, (600.0, 400.0))
    assert sem["n_verticales"] >= 3


def test_nelder_mead_minimiza_cuadratica():
    f = lambda v: (v[0] - 3.0) ** 2 + (v[1] + 1.0) ** 2
    v, _c = AC.nelder_mead(f, [0.0, 0.0], [1.0, 1.0], [(-10, 10), (-10, 10)])
    assert abs(v[0] - 3.0) < 0.01 and abs(v[1] + 1.0) < 0.01


def test_proyeccion_vectorizada_igual_que_pose():
    """La ruta rápida (numpy) debe coincidir con la escalar de plano3d_pose."""
    geo = AC.preparar_geometria(PLANTA)
    cam = AC.cam_de_pose(POSE_REAL, 720 / 404.0)
    tam = (720.0, 404.0)
    pr = AC.proyectar_np(geo, cam, PLANTA["cota"], tam)
    import math as _m
    ox, oy, oz = P.origen_de(cam, PLANTA["cota"])
    yaw = _m.radians(cam["rumbo"])
    for i in range(0, geo["n"], 7):
        px, py, pz = geo["P"][i]
        fwd = (px - ox) * _m.cos(yaw) + (pz - oz) * _m.sin(yaw)
        r = P.pixel_de_punto(cam, tuple(geo["P"][i]), PLANTA["cota"], canvas=tam,
                             fov_h=cam["fov"], lente_nombre=cam["lente"], tam=tam)
        if fwd <= 0.2:
            # Casi perpendicular al eje óptico: la ruta rápida lo descarta a
            # propósito (tangente inestable), la escalar aún lo proyecta.
            continue
        if r is None:
            assert not bool(pr["valido"][i])
            continue
        assert pr["valido"][i]
        assert abs(pr["u"][i] - r[0]) < 0.6
        assert abs(pr["v"][i] - r[1]) < 0.6
