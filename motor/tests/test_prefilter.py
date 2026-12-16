"""Prefiltro de recortes de cara (spec 50, Fase 1)."""
from __future__ import annotations

import numpy as np

from motor.core.prefilter import (
    denoise_light, estimate_motion_blur, upscale_crop)


def _imagen(ruido: bool = False):
    img = np.zeros((40, 40, 3), dtype=np.uint8)
    img[:, :20] = 200
    if ruido:
        rng = np.random.default_rng(7)
        img = np.clip(img.astype(np.int16) + rng.integers(-25, 25, img.shape),
                      0, 255).astype(np.uint8)
    return img


def test_upscale_aumenta_el_lado():
    out = upscale_crop(_imagen(), 2.0)
    assert out.shape[0] == 80 and out.shape[1] == 80


def test_upscale_respeta_max_side():
    out = upscale_crop(_imagen(), 10.0, max_side=100)
    assert max(out.shape[:2]) == 100


def test_upscale_factor_invalido_devuelve_la_entrada():
    img = _imagen()
    assert upscale_crop(img, 0.0).shape == img.shape
    assert upscale_crop(img, float("nan")).shape == img.shape


def test_denoise_suaviza_ruido():
    ruidosa = _imagen(ruido=True)
    limpia = denoise_light(ruidosa)
    assert limpia.shape == ruidosa.shape
    assert float(limpia.std()) <= float(ruidosa.std()) + 1e-6


def test_estimate_motion_blur_positivo_en_bordes():
    assert estimate_motion_blur(_imagen()) > 0.0
