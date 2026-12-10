"""Tests del ajuste de pose por puntos (motor/core/plano3d_puntos.py)."""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_lente as L  # noqa: E402
from motor.core import plano3d_pose as P  # noqa: E402
from motor.core import plano3d_puntos as PT  # noqa: E402
from motor.core import plano3d_wireframe as W  # noqa: E402

PLANTA = {
    "id": 1, "cota": 0.0, "alto": 2.7,
    "contorno": [[0, 0], [7, 0], [7, 5], [0, 5]],
    "muros": [
        {"x1": 0, "z1": 0, "x2": 7, "z2": 0, "alto": 2.7},
        {"x1": 7, "z1": 0, "x2": 7, "z2": 5, "alto": 2.7},
        {"x1": 7, "z1": 5, "x2": 0, "z2": 5, "alto": 2.7},
        {"x1": 0, "z1": 5, "x2": 0, "z2": 0, "alto": 2.7},
    ],
    "puertas": [{"x": 3.5, "z": 0, "ancho": 1.0, "eje": "x"}],
    "mobiliario": [{"tipo": "mesa", "x": 2, "z": 2.5, "w": 1.2, "d": 0.8,
                    "alto": 0.75, "giro": 0}],
}

POSE = {"x": 3.5, "z": 0.6, "alto": 2.4, "rumbo": 90.0, "pitch": 16.0,
        "roll": 0.0, "fov": 68.0, "lente": "rectilinea", "k1": 0.0, "k2": 0.0,
        "aspecto": 16 / 9}


def test_hitos_unicos_y_con_peso():
    hitos = PT.hitos_de_planta(PLANTA)
    assert len(hitos) >= 12
    pares = [(h["p"][0], h["p"][1], h["p"][2]) for h in hitos]
    assert len(pares) == len(set(pares)), "hay hitos duplicados"
    pesos = {h["tipo"]: h["peso"] for h in hitos}
    assert pesos["puerta_jamba"] > pesos["mueble"]


def test_sugerir_devuelve_puntos_dentro_del_cuadro():
    pts = PT.sugerir(PLANTA, POSE, 0.0, (750.0, 562.0), max_puntos=10)
    assert 4 <= len(pts) <= 10
    for p in pts:
        assert 0 <= p["img"][0] <= 750 and 0 <= p["img"][1] <= 562
        assert len(p["world"]) == 3


def test_sugerir_reparte_los_puntos():
    pts = PT.sugerir(PLANTA, POSE, 0.0, (750.0, 562.0), max_puntos=8)
    xs = [p["img"][0] for p in pts]
    ys = [p["img"][1] for p in pts]
    # Máxima dispersión: no todos pegados en un rincón.
    assert max(xs) - min(xs) > 150
    assert max(ys) - min(ys) > 100


def test_residuos_cero_con_la_pose_exacta():
    hitos = PT.hitos_de_planta(PLANTA)
    pares = []
    for h in hitos[:6]:
        r = P.pixel_de_punto(POSE, h["p"], 0.0, canvas=(750.0, 562.0),
                             fov_h=POSE["fov"], lente_nombre=POSE["lente"],
                             tam=(750.0, 562.0))
        if r is None:
            continue
        pares.append({"img": [r[0], r[1]], "world": list(h["p"])})
    errs = PT.residuos_de(pares, POSE, 0.0, (750.0, 562.0))
    assert max(errs) < 1e-6


def test_ajustar_recupera_la_pose():
    pares = []
    for h in PT.hitos_de_planta(PLANTA):
        r = P.pixel_de_punto(POSE, h["p"], 0.0, canvas=(750.0, 562.0),
                             fov_h=POSE["fov"], lente_nombre=POSE["lente"],
                             tam=(750.0, 562.0))
        if r is None:
            continue
        pares.append({"img": [r[0], r[1]], "world": list(h["p"])})
    assert len(pares) >= 8

    partida = dict(POSE, rumbo=80.0, pitch=22.0, fov=76.0, x=3.2)
    res = PT.ajustar(pares, partida, 0.0, (750.0, 562.0))
    assert res["ok"] is True
    assert res["residuo_px"] < 3.0, res
    assert abs(res["pose"]["rumbo"] - POSE["rumbo"]) < 3.0, res["pose"]
    assert abs(res["pose"]["pitch"] - POSE["pitch"]) < 3.0, res["pose"]
    assert abs(res["pose"]["fov"] - POSE["fov"]) < 5.0, res["pose"]
    assert res["fiable"] is True


def test_ajustar_tolera_un_punto_mal_marcado():
    pares = []
    for h in PT.hitos_de_planta(PLANTA):
        r = P.pixel_de_punto(POSE, h["p"], 0.0, canvas=(750.0, 562.0),
                             fov_h=POSE["fov"], lente_nombre=POSE["lente"],
                             tam=(750.0, 562.0))
        if r is None:
            continue
        pares.append({"img": [r[0], r[1]], "world": list(h["p"])})
    assert len(pares) >= 8
    # Estropea el cuarto par REALMENTE proyectado (error de marcado grande).
    pares[3]["img"] = [pares[3]["img"][0] + 130, pares[3]["img"][1] - 90]
    res = PT.ajustar(pares, dict(POSE, rumbo=85.0, pitch=20.0), 0.0, (750.0, 562.0))
    assert res["ok"] is True
    # La pose sigue saliendo bien aunque un punto esté mal.
    assert abs(res["pose"]["rumbo"] - POSE["rumbo"]) < 5.0, res
    assert res["atipico"] == 3, res["atipico"]


def test_ajustar_necesita_cuatro_puntos():
    res = PT.ajustar([{"img": [1, 1], "world": [0, 0, 0]}], POSE, 0.0)
    assert res["ok"] is False
    assert res["n"] == 1


def test_ajustar_con_puntos_solo_de_suelo():
    # Cámara más picada y angular: así entra bastante suelo en el encuadre.
    pose_suelo = dict(POSE, pitch=34.0, fov=82.0, alto=2.6)
    pares = []
    for h in PT.hitos_de_planta(PLANTA, denso=True):
        if not h["tipo"].startswith(("muro_suelo", "contorno")):
            continue
        r = P.pixel_de_punto(pose_suelo, h["p"], 0.0, canvas=(750.0, 562.0),
                             fov_h=pose_suelo["fov"], lente_nombre=pose_suelo["lente"],
                             tam=(750.0, 562.0))
        if r is None or not (0 <= r[0] <= 750 and 0 <= r[1] <= 562):
            continue
        pares.append({"img": [r[0], r[1]], "world": [h["p"][0], h["p"][2]]})
    assert len(pares) >= 5, len(pares)
    res = PT.ajustar(pares, dict(pose_suelo, rumbo=84.0, pitch=30.0),
                     0.0, (750.0, 562.0))
    assert res["ok"] is True
    assert res["residuo_px"] < 4.0, res
    assert abs(res["pose"]["rumbo"] - pose_suelo["rumbo"]) < 6.0, res["pose"]
