"""Tests del oráculo: criterios de cara utilizable y agrupado en pases."""
from __future__ import annotations

from tools.campania.oracle import (
    _iou,
    cara_utilizable,
    face_side_px,
    group_pases,
    motion_energy,
)


def test_face_side_y_cara_utilizable():
    pequeña = {"bbox": [0, 0, 10, 10], "det_score": 0.9, "faceness": 5.0}
    grande = {"bbox": [0, 0, 60, 60], "det_score": 0.9, "faceness": 5.0}
    nuca = {"bbox": [0, 0, 60, 60], "det_score": 0.9, "faceness": 0.5}
    borrosa = {"bbox": [0, 0, 60, 60], "det_score": 0.2, "faceness": 5.0}
    kw = dict(min_det=0.5, min_side=24.0, min_faceness=3.0)
    assert face_side_px(pequeña["bbox"]) == 10
    assert not cara_utilizable(pequeña, **kw)
    assert cara_utilizable(grande, **kw)
    assert not cara_utilizable(nuca, **kw)
    assert not cara_utilizable(borrosa, **kw)


def _det(ts, cx, cy=100, side=60, usable=True):
    return {"ts": ts, "bbox": [cx - side / 2, cy - side / 2,
                               cx + side / 2, cy + side / 2],
            "det_score": 0.9, "side_px": side, "faceness": 5.0,
            "usable": usable}


def test_group_pases_separa_por_iou_y_hueco():
    # Persona A cruzando x=100→140 y luego un hueco > max_gap, y persona B.
    dets = [_det(1.0, 100), _det(1.3, 110), _det(1.6, 120),
            _det(5.0, 300), _det(5.3, 310)]
    pases = group_pases(dets, iou_min=0.3, max_gap_s=1.5)
    assert len(pases) == 2
    assert pases[0]["n_frames"] == 3
    assert pases[1]["n_frames"] == 2
    assert all(p["usable"] for p in pases)
    # Los puntos conservan el tiempo y el centro.
    assert pases[0]["points"][0][0] == 1.0


def test_group_pases_marca_usable_solo_si_alguna_cara_utilizable():
    dets = [_det(1.0, 100, usable=False), _det(1.3, 105, usable=True)]
    pases = group_pases(dets)
    assert pases[0]["usable"] is True
    assert pases[0]["n_usables"] == 1


def test_motion_energy_sin_imagen_es_1():
    assert motion_energy(None, None) == 1.0


def test_pase_rapido_sin_solape_no_se_fragmenta():
    """Un pase que avanza más que su propio tamaño entre muestras debe seguir
    siendo un único pase (asociación por distancia de centroides)."""
    dets = [_det(1.0, 100, side=40), _det(1.33, 190, side=40),
            _det(1.66, 280, side=40)]
    # Sin distancia, el IoU es 0; comprobamos que ahora se unen.
    assert _iou(dets[0]["bbox"], dets[1]["bbox"]) == 0.0
    pases = group_pases(dets, iou_min=0.3, max_gap_s=1.5, dist_factor=2.5)
    assert len(pases) == 1 and pases[0]["n_frames"] == 3


def test_dos_personas_simultaneas_no_se_unen():
    dets = [_det(1.0, 100, side=40), _det(1.0, 600, side=40),
            _det(1.33, 110, side=40), _det(1.33, 610, side=40)]
    pases = group_pases(dets, iou_min=0.3, max_gap_s=1.5, dist_factor=2.5)
    assert len(pases) == 2


def test_pases_publica_cobertura_analizada_y_contadores(tmp_path):
    """Regresión: la cobertura debe calcularse con la ruta de la caché del
    segmento, no con el dict (si no, salía VACÍA y todo quedaba NO_EVALUABLE)."""
    import json
    import os
    from tools.campania.config import CampaniaConfig
    from tools.campania.oracle import dets_cache_path, pases
    from tools.campania.segments import build_manifest, segment_paths

    root = str(tmp_path)
    cfg = CampaniaConfig(root=root)
    ring = os.path.join(cfg.data_dir, "ring")
    avi, js = segment_paths(ring, "17", 1000.0)
    os.makedirs(os.path.dirname(avi), exist_ok=True)
    with open(avi, "wb") as fh:
        fh.write(b"\x00" * 10)
    with open(js, "w", encoding="utf-8") as fh:
        json.dump(build_manifest(camera_id="17", start_ts=1000.0, end_ts=1060.0,
                                 fps_target=3.0, width=704, height=576,
                                 source="substream", frames=[1000.0, 1060.0]), fh)
    with open(dets_cache_path(avi), "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "frames": 2, "analizados": 2, "detecciones": []}, fh)
    doc = pases(cfg)
    cam = doc["cameras"]["17"]
    assert cam["coverage"] == [[1000.0, 1060.0]]
    assert cam["segmentos"] == {"grabados": 1, "analizados": 1,
                                "pendientes": 0, "error": 0}
