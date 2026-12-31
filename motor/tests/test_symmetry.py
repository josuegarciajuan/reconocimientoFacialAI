"""F4 — simetría de perfil (offline, sin dependencias duras)."""
from __future__ import annotations

import numpy as np

from motor.core import symmetry


def test_mirror_half_preserves_shape_and_does_not_mutate():
    img = np.zeros((10, 8, 3), dtype=np.uint8)
    img[:, :4] = 7
    out = symmetry.mirror_half(img)
    assert out.shape == img.shape
    assert int(img[:, 4:].sum()) == 0          # original intacta
    assert np.array_equal(out[:, :4], out[:, 4:][:, ::-1])


def test_align_112():
    img = np.zeros((40, 30), dtype=np.uint8)
    out = symmetry.align_112(img)
    assert out.shape == (112, 112)


def test_symmetry_embedding_none_sin_embedder():
    img = np.zeros((10, 8), dtype=np.uint8)
    assert symmetry.symmetry_embedding(None, img) is None


def test_flag_off():
    from motor.core.config import Config
    cfg = Config()
    cfg.symmetry = "off"
    assert symmetry.enabled(cfg) is False


def test_mirror_right_usa_la_mitad_derecha_como_visible():
    img = np.zeros((4, 8), dtype=np.uint8)
    img[:, 4:] = 9          # visible a la derecha
    out = symmetry.mirror_half(img, side="right")
    assert np.array_equal(out, symmetry.mirror_half(img[:, ::-1].copy()))
    # La mitad visible (derecha) se conserva y se refleja a la izquierda.
    assert np.array_equal(out[:, 4:], img[:, 4:])
    assert np.array_equal(out[:, :4], img[:, 4:][:, ::-1])


def test_lado_visible_segun_pose():
    assert symmetry.side_for_pose("pi") == "left"
    assert symmetry.side_for_pose("pd") == "right"
    assert symmetry.side_for_pose("m45i") == "left"
    assert symmetry.side_for_pose("m45d") == "right"
    assert symmetry.side_for_pose(None) == "left"
