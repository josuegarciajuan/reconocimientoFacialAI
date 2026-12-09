"""Tests de la verificación de encuadre (motor/core/plano3d_frame_verify.py).

No requieren OpenCV: si falta, `verificar()` degrada y devuelve metodo "none"
sin lanzar. Cuando OpenCV está disponible se comprueba el caso de imágenes
idénticas (alta confianza).
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from motor.core import plano3d_frame_verify as fv  # noqa: E402


def test_verificar_falta_imagen():
    res = fv.verificar("/ruta/que/no/existe.jpg", "/tampoco.jpg")
    assert res["ok"] is True
    assert res["confidence"] == 0.0
    assert res["metodo"] in ("none",)


def test_verificar_sin_cv2_degrada(monkeypatch=None):
    if fv.cv2 is None:
        res = fv.verificar("a.jpg", "b.jpg")
        assert res["ok"] is True
        assert res["metodo"] == "none"


def test_verificar_imagenes_identicas_alta_confianza():
    if fv.cv2 is None or fv.np is None:
        return  # sin OpenCV no hay nada que comprobar
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    img = np.zeros((240, 320), dtype=np.uint8)
    for i in range(0, 240, 20):
        img[i:i + 6, :] = 255
    for j in range(0, 320, 20):
        img[:, j:j + 6] = 255
    # Ruido reproducible para dar textura a ORB.
    rng = np.random.default_rng(7)
    img = (img.astype("int16") + rng.integers(-25, 25, img.shape)).clip(0, 255).astype("uint8")

    with tempfile.TemporaryDirectory() as d:
        a = os.path.join(d, "a.jpg")
        b = os.path.join(d, "b.jpg")
        cv2.imwrite(a, img)
        cv2.imwrite(b, img)
        res = fv.verificar(a, b)
    assert res["ok"] is True
    assert res["confidence"] >= 0.62
