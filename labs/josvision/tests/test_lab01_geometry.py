"""Geometría invertible de recorte/escala/relleno (ida y vuelta < 1 px)."""
import random

import pytest

from josvision_lab.providers.geometry import frame_geometry


def test_letterbox_roundtrip_all_aspects():
    cases = [((1920, 1080), (192, 256)), ((1000, 1000), (192, 256)),
             ((640, 480), (192, 256)), ((1280, 720), (256, 256))]
    for src, dst in cases:
        g = frame_geometry(src, dst)
        for _ in range(300):
            x = random.uniform(0, src[0])
            y = random.uniform(0, src[1])
            xi, yi = g.to_input(x, y)
            xn, yn = g.from_input(xi, yi)
            assert abs(xn * src[0] - x) < 1e-6
            assert abs(yn * src[1] - y) < 1e-6
            assert abs(xn - x / src[0]) < 1e-6
            # Idempotencia de ida->vuelta->ida
            xi2, yi2 = g.to_input(xn * src[0], yn * src[1])
            assert abs(xi2 - xi) < 1e-6 and abs(yi2 - yi) < 1e-6


def test_crop_and_letterbox_roundtrip_within_one_pixel():
    g = frame_geometry((1920, 1080), (192, 256), crop=(300, 100, 1500, 950))
    for x, y in [(300, 100), (900, 500), (1499, 949), (600, 300)]:
        xi, yi = g.to_input(x, y)
        X, Y = g.from_input_px(xi, yi)
        assert abs(X - x) < 1e-6 and abs(Y - y) < 1e-6
    xn, yn = g.from_input(*g.to_input(900, 500))
    assert abs(xn * 1920 - 900) < 1e-3 and abs(yn * 1080 - 500) < 1e-3


def test_padding_and_inside_source():
    g = frame_geometry((1000, 1000), (192, 256))     # cuadrado -> barras verticales
    assert g.resized_size == (192, 192)
    assert g.pad == (0, 32)
    assert g.in_source(0.5, 0.5) and g.in_source(0.0, 0.0) and g.in_source(1.0, 1.0)
    # Un punto en la barra de relleno (y_in=0) cae fuera del original.
    xn, yn = g.from_input(96, 0)
    assert not g.in_source(xn, yn)
    with pytest.raises(ValueError):
        frame_geometry((0, 10), (10, 10))
