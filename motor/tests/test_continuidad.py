"""Continuidad espaciotemporal (spec 36).

Los números salen del estudio real de producción `mail` (2026-12-07):
- duplicado 3↔5: pases en el MISMO punto (0,02-0,30 lados, IoU 0,36-0,64) a
  26-44 s (el primero medido, a 9,9 s, fue solo el máximo del par);
- personas distintas (1↔2, 1↔4, 1↔8, 3↔4): distancia MÍNIMA 2,97-9,62 lados.
"""
from __future__ import annotations

from motor.core.config import Config
from motor.core.continuity import (
    bbox_geometry,
    blocking_pairs,
    continuity_links,
    is_continuation,
)


def _row(person, ts, bbox, camera="cam1", face_side=60.0, score=0.8,
         second=0.0, second_person=None):
    return {"ts": ts, "camera_id": camera, "person": person, "bbox": bbox,
            "face_side": face_side, "score": score, "second": second,
            "second_person": second_person}


def _cfg(**kw):
    cfg = Config()
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# -- geometría ---------------------------------------------------------------

def test_bbox_geometry_tolera_bbox_vacio_o_none():
    assert bbox_geometry(None, [1, 2, 3, 4])[0] == float("inf")
    assert bbox_geometry([], []) == (float("inf"), 0.0, 0.0)
    assert bbox_geometry([1, 2], [1, 2, 3, 4])[1] == 0.0
    dist, iou, side = bbox_geometry([0, 0, 10, 10], [0, 0, 10, 10])
    assert dist == 0.0 and iou == 1.0 and side == 10.0


def test_bbox_geometry_caja_desordenada_se_normaliza():
    dist, iou, side = bbox_geometry([10, 10, 0, 0], [0, 0, 10, 10])
    assert dist == 0.0 and iou == 1.0 and side == 10.0


# -- is_continuation ---------------------------------------------------------

def test_continuidad_par_duplicado_3_5():
    """Misma posición, 9,9 s: el corte de pista medido."""
    a = _row("3", 1000.0, [100, 100, 160, 160])
    b = _row("5", 1009.9, [101, 101, 161, 161])
    assert is_continuation(a, b, _cfg()) is True


def test_no_continuidad_par_distinto_1_4():
    """Misma cámara, 8,7 s, pero a 4-5 lados de cara: dos personas."""
    a = _row("1", 1000.0, [100, 100, 160, 160])
    b = _row("4", 1008.7, [400, 300, 460, 360])
    assert is_continuation(a, b, _cfg()) is False


def test_continuidad_exige_misma_camara_y_ventana():
    a = _row("3", 1000.0, [100, 100, 160, 160], camera="cam1")
    b = _row("5", 1001.0, [100, 100, 160, 160], camera="cam2")
    assert is_continuation(a, b, _cfg()) is False
    c = _row("5", 1100.0, [100, 100, 160, 160], camera="cam1")
    assert is_continuation(a, c, _cfg()) is False


def test_continuidad_por_iou_aunque_el_centro_se_desplace():
    # Desplazada ~0,33 lados (bajo el máximo 0,5) con solape alto: continua.
    a = _row("3", 1000.0, [100, 100, 160, 160])
    b = _row("5", 1002.0, [120, 100, 180, 160])
    assert is_continuation(a, b, _cfg()) is True


def test_continuidad_ventana_60s_cubre_el_corte_real():
    """El pase real del corte 3↔5 estaba a 27,9 s, no a 9,9 s.

    Con la ventana de 20 s (primera versión) el caso medido en producción NO se
    veía; la ventana es de 60 s.
    """
    a = _row("3", 1000.0, [442, 122, 514, 211])
    b = _row("5", 1027.9, [431, 146, 490, 205])
    assert is_continuation(a, b, _cfg()) is True


# -- blocking_pairs ----------------------------------------------------------

def test_blocking_pairs_no_bloquea_corte_de_pista():
    a = _row("3", 1000.0, [100, 100, 160, 160])
    b = _row("5", 1009.9, [101, 101, 161, 161])
    assert blocking_pairs([a, b], _cfg()) == set()


def test_blocking_pairs_bloquea_dos_personas_a_la_vez_en_sitios_distintos():
    a = _row("1", 1000.0, [100, 100, 160, 160])
    b = _row("2", 1002.0, [400, 300, 460, 360])
    assert blocking_pairs([a, b], _cfg()) == {frozenset(("1", "2"))}


def test_blocking_pairs_no_bloquea_fuera_de_ventana():
    a = _row("1", 1000.0, [100, 100, 160, 160])
    b = _row("2", 1100.0, [400, 300, 460, 360])
    assert blocking_pairs([a, b], _cfg()) == set()


def test_blocking_pairs_no_bloquea_si_hay_un_pase_en_el_mismo_punto():
    """Un pase en el mismo sitio basta: pudo ser el mismo cuerpo.

    Regresión del fallo de la primera versión: bloquear por "algún pase lejos"
    bloqueaba el propio corte de pista (la persona andando tiene pases próximos
    en el tiempo y separados en la imagen).
    """
    a1 = _row("3", 1000.0, [100, 100, 160, 160])
    a2 = _row("3", 1030.0, [400, 300, 460, 360])     # mismo cuerpo, más lejos
    b = _row("5", 1001.0, [101, 101, 161, 161])      # en el mismo punto que a1
    assert blocking_pairs([a1, a2, b], _cfg()) == set()


# -- continuity_links --------------------------------------------------------

def test_links_encuentra_3_5_y_exige_coseno():
    a = _row("3", 1000.0, [100, 100, 160, 160], second=0.33, second_person="5")
    b = _row("5", 1009.9, [101, 101, 161, 161], second=0.31, second_person="3")
    links = continuity_links([a, b], _cfg())
    assert len(links) == 1
    link = links[0]
    assert {link["a"], link["b"]} == {"3", "5"}
    assert link["score"] >= 0.31
    assert link["iou"] > 0.3
    # Por debajo del suelo biométrico (0,18) no hay enlace aunque la posición
    # sea idéntica: la evidencia física sola nunca fusiona.
    a2 = dict(a, second=0.10)
    b2 = dict(b, second=0.10)
    assert continuity_links([a2, b2], _cfg()) == []


def test_links_no_usa_second_sin_identidad():
    """Un `second` huérfano puede ser una tercera persona: no enlaza."""
    a = _row("3", 1000.0, [100, 100, 160, 160], second=0.99)
    b = _row("5", 1009.9, [101, 101, 161, 161], second=0.99)
    assert continuity_links([a, b], _cfg()) == []


def test_links_usa_el_score_de_galeria_sobre_el_ledger():
    """En el servicio el coseno sale de los centroides, no de `second`.

    El ledger histórico no trae `second_person`; sin `score_fn` un par antiguo
    no enlaza (conservador). Con `score_fn` se recupera el caso real 3↔5.
    """
    a = _row("3", 1000.0, [442, 122, 514, 211])
    b = _row("5", 1027.9, [431, 146, 490, 205])
    assert continuity_links([a, b], _cfg()) == []
    links = continuity_links([a, b], _cfg(), score_fn=lambda x, y: 0.33)
    assert len(links) == 1 and links[0]["score"] == 0.33
    # El impostor limpio medido (1↔6 = 0,16) queda por debajo del suelo.
    assert continuity_links([a, b], _cfg(), score_fn=lambda x, y: 0.16) == []


# -- escalera previa al nacimiento ------------------------------------------

def _cascade(**kw):
    from motor.core.stream_cascade import StreamCascade
    cfg = _cfg(**kw)
    cfg.stream_cascade = True
    cfg.stream_torso_enabled = False
    cfg.silueta_enabled = False
    cfg.centroid_match_threshold = 0.45      # el top 0,25 no es match biométrico
    cfg.centroid_new_low_floor = 0.20
    cfg.stream_cascade_topk = 3
    return StreamCascade(store=None, cfg=cfg, ruta="/tmp/nonexistent", local_id=1)


def test_birth_check_asigna_por_continuidad_de_corte_de_pista():
    cascade = _cascade()
    res = cascade.birth_check(
        scores={"P2": 0.25}, pose_label="m45d", sharpness=80.0,
        recent_passes=[_row("P2", 1000.0, [100, 100, 160, 160])],
        current={"ts": 1009.9, "camera_id": "cam1",
                 "bbox": [101, 101, 161, 161], "face_side": 60.0})
    assert res["person"] == "P2" and res["assigned_by"] == "continuity"
    assert res["detail"]["dt"] == 9.9 and res["detail"]["iou"] > 0.3


def test_birth_check_no_asigna_por_continuidad_si_el_pase_esta_lejos():
    cascade = _cascade()
    res = cascade.birth_check(
        scores={"P2": 0.25}, pose_label="m45d", sharpness=80.0,
        recent_passes=[_row("P2", 1000.0, [400, 300, 460, 360])],
        current={"ts": 1008.7, "camera_id": "cam1",
                 "bbox": [100, 100, 160, 160], "face_side": 60.0})
    assert res["person"] is None and res["assigned_by"] is None


def test_birth_check_no_asigna_si_dos_candidatos_estan_empatados():
    cascade = _cascade()
    res = cascade.birth_check(
        scores={"P1": 0.26, "P2": 0.25}, pose_label="m45d", sharpness=80.0,
        recent_passes=[_row("P2", 1000.0, [100, 100, 160, 160])],
        current={"ts": 1009.9, "camera_id": "cam1",
                 "bbox": [101, 101, 161, 161], "face_side": 60.0})
    assert res["person"] is None
