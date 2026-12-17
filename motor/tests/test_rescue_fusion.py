"""Tests V3/F11B — fusión temporal alineada por kps (rescue_fusion)."""
from __future__ import annotations

import cv2
import numpy as np

from motor.core import rescue_fusion as rf
from motor.core.prefilter import average_crops


def _clean_pattern():
    h = w = 96
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = (120
            + 38 * np.sin(xx / 5.0) * np.cos(yy / 6.0)
            + 26 * np.sign(np.sin(xx / 3.0))
            - 22 * np.sign(np.cos(yy / 4.0)))
    base = np.clip(base, 0, 255).astype(np.uint8)
    # Detalle tipo ojos/boca para que el Laplaciano tenga señal.
    base[22:34, 24:38] = 245
    base[22:34, 58:72] = 245
    base[56:64, 34:62] = 20
    return np.dstack([base, base, base])


def _base_kps():
    return np.array([[24.0, 28.0], [70.0, 28.0], [48.0, 48.0],
                     [30.0, 70.0], [68.0, 70.0]], dtype=np.float32)


def _transform(img, dx, dy, angle=0.0):
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    M[0, 2] += dx
    M[1, 2] += dy
    return cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REPLICATE)


def _apply_affine_pts(pts, dx, dy, angle=0.0, h=96, w=96):
    M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    M[0, 2] += dx
    M[1, 2] += dy
    p = np.asarray(pts, dtype=np.float32)
    return (p @ M[:, :2].T) + M[:, 2]


def _shifted_material():
    clean = _clean_pattern()
    kps0 = _base_kps()
    rng = np.random.default_rng(7)
    specs = [(0.0, 0.0, 0.0), (4.0, -3.0, 1.5), (-3.0, 4.0, -1.0),
             (2.0, 2.0, 0.8)]
    out = []
    for i, (dx, dy, ang) in enumerate(specs):
        img = _transform(clean, dx, dy, ang).astype(np.float32)
        if i:
            noise = rng.normal(0.0, 4.0, img.shape).astype(np.float32)
            img = np.clip(img + noise, 0, 255)
        img = img.astype(np.uint8)
        kps = _apply_affine_pts(kps0, dx, dy, ang)
        out.append((img, kps.astype(np.float32), 1000.0 + i))
    return out, clean


def test_rescue_fusion_alineada_reduce_error_frente_mediana_sin_alinear():
    material, clean = _shifted_material()
    res = rf.fuse_material(material, max_frames=4, min_frames=2,
                           max_residual=0.35, min_corr=0.25)
    assert res.fused is True and res.aligned is True and res.reliable is True
    assert res.used >= 3
    assert res.image is not None and res.image.shape == clean.shape
    # La mediana sin alinear (average_crops) mezcla posiciones desplazadas.
    unaligned = average_crops([m[0] for m in material])
    err_aligned = float(np.mean(np.abs(
        res.image.astype(np.float32) - clean.astype(np.float32))))
    err_unaligned = float(np.mean(np.abs(
        unaligned.astype(np.float32) - clean.astype(np.float32))))
    assert err_aligned < err_unaligned
    # average_crops con kps_list usa la misma fusión alineada (C7).
    aligned_crops = average_crops(
        [m[0] for m in material],
        kps_list=[m[1] for m in material])
    err_crops = float(np.mean(np.abs(
        aligned_crops.astype(np.float32) - clean.astype(np.float32))))
    assert err_crops < err_unaligned
    # Determinismo: mismos inputs -> misma salida exacta.
    res2 = rf.fuse_material(material, max_frames=4, min_frames=2,
                            max_residual=0.35, min_corr=0.25)
    assert np.array_equal(res.image, res2.image)
    assert res.weights == res2.weights


def test_rescue_fusion_rechaza_fotogramas_incompatibles():
    rng = np.random.default_rng(11)
    kps = _base_kps()
    a = np.clip(rng.normal(120, 40, (96, 96, 3)), 0, 255).astype(np.uint8)
    b = np.clip(rng.normal(30, 90, (96, 96, 3)), 0, 255).astype(np.uint8)
    res = rf.fuse_material([(a, kps, 1.0), (b, kps, 2.0)],
                           max_frames=4, min_frames=2)
    assert res.fused is False
    assert res.used == 1
    assert res.aligned is False
    assert res.rejected
    assert "appearance" in res.rejected or "residual" in res.rejected
    assert res.image is not None


def test_rescue_fusion_no_fusiona_personas_diferentes():
    # Dos patrones claramente distintos (uno claro y otro oscuro/opuesto) con
    # geometrías de kps diferentes: no debe fusionarse en una cara inventada.
    a = _clean_pattern()
    b = 255 - a
    kps_a = _base_kps()
    kps_b = _base_kps() * 0.62 + 8.0
    res = rf.fuse_material([(a, kps_a, 1.0), (b, kps_b, 2.0)],
                           max_frames=4, min_frames=2)
    assert res.fused is False and res.used == 1
    assert res.rejected


def test_rescue_fusion_un_recorte_y_entradas_invalidas():
    clean = _clean_pattern()
    kps = _base_kps()
    res = rf.fuse_material([(clean, kps, 1000.0)], min_frames=2)
    assert res.fused is False and res.used == 1 and res.aligned is False
    assert res.image.shape == clean.shape
    assert res.reason == "single_frame"
    # Sin material válido: no hay imagen.
    empty = rf.fuse_material([], min_frames=2)
    assert empty.image is None and empty.used == 0
    # Crop demasiado pequeño o kps ausente -> rechazado explícitamente.
    bad = rf.fuse_material([
        (np.zeros((8, 8, 3), np.uint8), kps, 1.0),
        (clean, None, 2.0),
    ])
    assert bad.fused is False and bad.used == 0
    assert bad.rejected.get("bad_crop", 0) >= 1
    assert bad.rejected.get("no_kps", 0) >= 1


def test_rescue_fusion_ttl_y_determinismo_de_pesos():
    material, _clean = _shifted_material()
    # Todos los frames caducados -> sin material válido.
    expired = rf.fuse_material(material, now=2000.0, max_age_s=30.0)
    assert expired.image is None
    assert expired.rejected.get("ttl", 0) == len(material)
    # Peso por nitidez/calidad: imagen con más detalle pesa más.
    smooth = np.full((64, 64, 3), 128, np.uint8)
    textured = _clean_pattern()[:64, :64]
    assert rf.frame_weight((textured, _base_kps(), 1.0)) > \
        rf.frame_weight((smooth, _base_kps(), 1.0))
