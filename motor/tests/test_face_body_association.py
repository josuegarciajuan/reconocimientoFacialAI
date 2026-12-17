"""Tests V3/F7 — asociación cara ↔ región corporal/movimiento.

Cubre: regiones corporales preferidas sobre movimiento, fallback a movimiento
sin inventar personas, asociación 1-a-1 (una cara no resuelve dos regiones
solapadas), tres personas próximas/cruzándose y normalización de coordenadas.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from motor.core.face_body_association import (
    Region, associate_faces_to_regions, regions_from_body_tracks,
    regions_from_motion, select_person_regions)


def _face(x1, y1, x2, y2, score=0.8):
    return SimpleNamespace(bbox=(x1, y1, x2, y2), det_score=score)


def test_sin_regiones_no_inventa_personas():
    shape = (480, 640)
    assert select_person_regions(None, None, shape) == []
    assert regions_from_body_tracks([], shape) == []
    assert regions_from_motion(None, shape) == []
    assert regions_from_motion((0.0, 0.0, 0.0, 0.0), shape) == []
    face = _face(100, 100, 140, 140)
    res = associate_faces_to_regions([face], [], shape)
    assert res.regions == []
    assert res.unresolved == []
    assert res.unassigned_faces == [0]
    assert res.face_region == {}


def test_prefiere_cuerpos_y_usa_movimiento_solo_si_faltan():
    shape = (400, 400)
    bodies = [{"track_key": "b1", "bbox": [0.1, 0.1, 0.5, 0.9]}]
    regs = select_person_regions(bodies, (0.5, 0.5, 0.9, 0.9), shape)
    assert len(regs) == 1 and regs[0].kind == "body"
    assert regs[0].track_key == "b1"
    # Sin cuerpos fiables: usa el ROI de movimiento (no inventa una persona más).
    regs2 = select_person_regions([], (0.25, 0.25, 0.75, 0.75), shape)
    assert len(regs2) == 1 and regs2[0].kind == "motion"
    assert regs2[0].bbox == (0.25, 0.25, 0.75, 0.75)
    # Cajas inválidas se descartan.
    bad = [{"track_key": "bad", "bbox": [0.5, 0.5, 0.5, 0.8]},
           {"track_key": "nan", "bbox": [float("nan"), 0, 1, 1]}]
    assert regions_from_body_tracks(bad, shape) == []


def test_una_cara_no_resuelve_dos_regiones_solapadas():
    """Una detección inicial no debe impedir buscar a la segunda persona."""
    shape = (400, 400)
    regs = [
        Region(bbox=(0.10, 0.10, 0.60, 0.90), kind="body", track_key="a"),
        Region(bbox=(0.35, 0.10, 0.85, 0.90), kind="body", track_key="b"),
    ]
    # La cara cae en el solapamiento (0.35..0.60) de ambas regiones.
    face = _face(150, 120, 240, 210)   # normalizado x 0.375..0.60
    res = associate_faces_to_regions([face], regs, shape)
    assert len(res.face_region) == 1
    assert len(res.region_face) == 1
    assert len(res.unresolved) == 1
    assert res.unresolved[0].track_key in ("a", "b")
    assert res.unassigned_faces == []


def test_tres_personas_proximas_cruzandose_cada_region_su_cara():
    shape = (480, 640)
    regs = [
        Region(bbox=(0.20, 0.20, 0.42, 0.95), kind="body", track_key="p1"),
        Region(bbox=(0.32, 0.20, 0.54, 0.95), kind="body", track_key="p2"),
        Region(bbox=(0.44, 0.20, 0.66, 0.95), kind="body", track_key="p3"),
    ]
    f1 = _face(150, 130, 200, 180)   # centro ~0.27
    f2 = _face(245, 130, 295, 180)   # centro ~0.42 (solapa p1/p2)
    f3 = _face(335, 130, 385, 180)   # centro ~0.56 (solapa p2/p3)
    res = associate_faces_to_regions([f1, f2, f3], regs, shape)
    assert len(res.face_region) == 3
    assert len(set(res.region_face.values())) == 3
    assert res.unresolved == []

    # Con solo la cara central, dos regiones quedan sin resolver.
    res1 = associate_faces_to_regions([f2], regs, shape)
    assert len(res1.region_face) == 1
    assert len(res1.unresolved) == 2


def test_normaliza_pixeles_y_rechaza_degeneradas():
    shape = (400, 800)  # h, w
    # Pistas en píxeles (valores > 1.5) -> se normalizan.
    regs = regions_from_body_tracks(
        [{"track_key": "px", "bbox": [80, 40, 400, 380]}], shape)
    assert len(regs) == 1
    x1, y1, x2, y2 = regs[0].bbox
    assert x1 == pytest.approx(0.1) and y1 == pytest.approx(0.1)
    assert x2 == pytest.approx(0.5) and y2 == pytest.approx(0.95)
    # Cara fuera de toda región: no se asocia ni resuelve la región.
    fuera = _face(650, 300, 700, 350)
    res = associate_faces_to_regions([fuera], regs, shape)
    assert res.face_region == {}
    assert len(res.unresolved) == 1
    assert res.unassigned_faces == [0]
    # Bbox de cara degenerada/no finita no rompe.
    mala = SimpleNamespace(bbox=(float("nan"), 0, 10, 10), det_score=0.5)
    res2 = associate_faces_to_regions([mala], regs, shape)
    assert res2.face_region == {}
    assert res2.unassigned_faces == [0]
