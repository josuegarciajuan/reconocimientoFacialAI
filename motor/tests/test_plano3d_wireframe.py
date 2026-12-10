"""Tests del alambre de la maqueta (motor/core/plano3d_wireframe.py)."""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_pose as P  # noqa: E402
from motor.core import plano3d_wireframe as W  # noqa: E402

PLANTA = {
    "id": 1, "cota": 3.0, "alto": 2.7,
    "contorno": [[0, 0], [6, 0], [6, 4], [0, 4]],
    "muros": [{"x1": 0, "z1": 2, "x2": 6, "z2": 2, "alto": 2.7}],
    "puertas": [{"x": 3, "z": 2, "ancho": 1.0, "eje": "x"}],
    "mobiliario": [{"x": 1, "z": 1, "w": 1, "d": 0.8, "alto": 0.75, "giro": 0}],
}

CAM = {"x": 3.0, "z": 0.5, "alto": 2.4, "rumbo": 90.0, "pitch": 25.0,
       "roll": 0.0, "fov": 70.0, "lente": "rectilinea", "aspecto": 16 / 9}


def test_aristas_incluye_muro_puerta_y_mueble():
    tipos = [a["tipo"] for a in W.aristas_de_planta(PLANTA)]
    assert "muro_suelo" in tipos and "muro_vert" in tipos
    assert tipos.count("puerta_jamba") == 2
    assert "puerta_dintel" in tipos
    assert "mueble" in tipos
    assert "contorno" in tipos


def test_pesos_ordenados_por_fiabilidad():
    aristas = W.aristas_de_planta(PLANTA)
    peso = {a["tipo"]: a["peso"] for a in aristas}
    assert peso["muro_suelo"] >= peso["contorno"]
    assert peso["puerta_jamba"] >= peso["mueble"]
    assert peso["sala"] if "sala" in peso else True


def test_cotas_respetadas():
    for a in W.aristas_de_planta(PLANTA):
        for p in (a["p1"], a["p2"]):
            assert p[1] >= PLANTA["cota"] - 1e-9
            assert p[1] <= PLANTA["cota"] + 3.5


def test_proyeccion_descarta_lo_que_queda_detras():
    # Cámara al este del local mirando hacia el este: la planta queda detrás.
    cam = dict(CAM, x=40.0, z=0.5, rumbo=0.0)
    poli = W.proyectar(W.aristas_de_planta(PLANTA), cam, PLANTA["cota"],
                       canvas=(750, 562), tam=(750.0, 562.0))
    assert poli == []
    pts, _ = W.puntos_visibles(PLANTA, cam, PLANTA["cota"], canvas=(750, 562),
                               tam=(750.0, 562.0))
    assert pts == []


def test_puntos_visibles_recorta_al_fotograma():
    pts, poli = W.puntos_visibles(PLANTA, CAM, PLANTA["cota"],
                                  canvas=(750, 562), tam=(750.0, 562.0))
    assert poli and pts
    for p in pts:
        assert 0 <= p["x"] < 750 and 0 <= p["y"] < 562
        assert p["peso"] > 0


def test_occlusion_tapa_lo_que_hay_detras_del_muro():
    # Muro pegado a la cámara: el mobiliario de detrás debe desaparecer.
    planta = dict(PLANTA)
    planta["muros"] = [{"x1": 0, "z1": 1.0, "x2": 6, "z2": 1.0, "alto": 3.0}]
    planta["mobiliario"] = [{"x": 3, "z": 3, "w": 2, "d": 1, "alto": 0.75, "giro": 0}]
    pts, _ = W.puntos_visibles(planta, CAM, PLANTA["cota"], canvas=(750, 562),
                               tam=(750.0, 562.0))
    tipos = {p["tipo"] for p in pts}
    assert "mueble" not in tipos


def test_muestras_3d_densidad():
    m = W.muestras_3d(PLANTA, paso_m=0.3)
    assert len(m) > 50
    for x in m[:20]:
        assert len(x["p"]) == 3 and math.isclose(sum(v * v for v in x["dir"]), 1.0, rel_tol=1e-6)


def test_caras_de_muro_cuatro_esquinas():
    caras = W.caras_de_muro(PLANTA)
    assert len(caras) == 1 and len(caras[0]) == 4
