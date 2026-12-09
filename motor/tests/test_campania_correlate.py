"""Tests de correlación: pases, cruces, estados y gates."""
from __future__ import annotations

from tools.campania.config import CampaniaConfig
from tools.campania.correlate import (
    correlate_crossings,
    correlate_pases,
    crossings_from_points,
    dedup_crossings,
)


def _cfg() -> CampaniaConfig:
    return CampaniaConfig(root=".", crossing_canvas=(750, 562),
                          crossing_margin_px=10.0, match_window_s=2.5,
                          crossing_window_s=3.0)


def test_cruce_direccion_y_punto():
    line = {"id": 2, "x1": 375, "y1": 0, "x2": 375, "y2": 562}
    pts = [[10.0, 300, 281], [11.0, 450, 281]]
    ev = crossings_from_points(pts, line, (750, 562), canvas=(750, 562))
    assert len(ev) == 1
    e = ev[0]
    assert e["linea_id"] == 2
    assert e["direccion"] == 2  # izquierda→derecha
    assert abs(e["x"] - 375) < 1.0


def test_cruce_fuera_del_segmento_no_cuenta():
    # Segmento corto en la parte superior: el paso por y=281 no lo toca.
    line = {"id": 9, "x1": 0, "y1": 0, "x2": 300, "y2": 0}
    pts = [[10.0, 375, -10], [11.0, 375, 10]]
    assert crossings_from_points(pts, line, (750, 562)) == []


def test_dedup_cruces():
    evs = [
        {"ts": 10.0, "linea_id": 2, "x": 1, "y": 1, "direccion": 1},
        {"ts": 10.8, "linea_id": 2, "x": 1, "y": 1, "direccion": 2},
        {"ts": 20.0, "linea_id": 2, "x": 1, "y": 1, "direccion": 1},
    ]
    out = dedup_crossings(evs, min_seconds=2.0)
    assert [e["ts"] for e in out] == [10.0, 20.0]


def test_correlate_pases_estados():
    cfg = _cfg()
    cam = {
        "camera_id": "15",
        "coverage": [[0.0, 1000.0]],
        "pases": [
            {"ts_ini": 100.0, "ts_fin": 110.0, "usable": True, "side_max": 40,
             "n_frames": 4, "points": []},
            {"ts_ini": 200.0, "ts_fin": 210.0, "usable": True, "side_max": 40,
             "n_frames": 4, "points": []},
            {"ts_ini": 2000.0, "ts_fin": 2010.0, "usable": True, "side_max": 40,
             "n_frames": 4, "points": []},
            {"ts_ini": 300.0, "ts_fin": 305.0, "usable": False, "side_max": 10,
             "n_frames": 2, "points": []},
        ],
    }
    avis = [{"id": 7, "camara_id": "15", "ts_ini": 104.0, "ts_fin": 106.0,
             "persona_id": 1, "estado": "asignado"}]
    res = correlate_pases(cam, avis, cfg)
    assert [p["status"] for p in res["pases"]] == [
        "PASS", "FAIL", "NO_EVALUABLE", "SIN_CARA"]


def test_correlate_crossings_perdido_pass_espurio():
    cfg = _cfg()
    linea = {"id": 2, "camara_id": "15", "x1": 375, "y1": 0,
             "x2": 375, "y2": 562, "eliminada": 0}
    cam = {
        "camera_id": "15",
        "frame_size": [750, 562],
        "pases": [{"usable": True, "points": [[10.0, 300, 281], [11.0, 450, 281]]}],
    }
    sin = correlate_crossings(cam, [linea], [], cfg)
    assert sin["perdidos"] == 1 and sin["espurios"] == 0

    guardado = [{"id": 55, "linea_id": 2, "ts": 10.5, "direccion": 2}]
    con = correlate_crossings(cam, [linea], guardado, cfg)
    assert con["perdidos"] == 0 and con["espurios"] == 0
    assert con["lineas"][0]["filas"][0]["status"] == "PASS"

    extra = guardado + [{"id": 56, "linea_id": 2, "ts": 50.0, "direccion": 1}]
    con2 = correlate_crossings(cam, [linea], extra, cfg)
    assert con2["espurios"] == 1


def test_estancia_cuenta_como_pase_registrado():
    """Mientras el stream no escribe avistamientos (F4b pendiente), la evidencia
    válida es la estancia del clasificador."""
    cfg = _cfg()
    cam = {
        "camera_id": "19",
        "coverage": [[0.0, 1000.0]],
        "pases": [{"ts_ini": 100.0, "ts_fin": 104.0, "usable": True,
                   "side_max": 50, "n_frames": 3, "points": []}],
    }
    estancias = [{"id": 9, "camara_id": "19", "persona_id": 3,
                  "fecha_ini": 102.0, "fecha_fin": 103.0}]
    res = correlate_pases(cam, [], cfg, estancias=estancias)
    p = res["pases"][0]
    assert p["status"] == "PASS"
    assert p["personas"] == [3]
    assert p["avistamientos"][0]["fuente"] == "estancia"


def test_cruce_de_pase_sin_cara_cuenta():
    """Un cruce real sin cara utilizable no debe marcarse como espurio."""
    cfg = _cfg()
    linea = {"id": 5, "camara_id": "17", "x1": 375, "y1": 0,
             "x2": 375, "y2": 562, "eliminada": 0}
    cam = {"camera_id": "17", "frame_size": [750, 562],
           "pases": [{"usable": False,
                      "points": [[10.0, 300, 281], [11.0, 450, 281]]}]}
    res = correlate_crossings(cam, [linea], [], cfg)
    assert res["esperados"] == 1


def test_pase_reciente_es_pendiente_no_fail():
    """Sin margen de ingesta, un pase recién visto se marcaría FAIL aunque el
    clasificador aún no lo haya procesado."""
    cfg = _cfg()
    cam = {"camera_id": "18", "coverage": [[0.0, 10000.0]],
           "pases": [{"ts_ini": 1000.0, "ts_fin": 1004.0, "usable": True,
                      "side_max": 40, "n_frames": 3, "points": []}]}
    res = correlate_pases(cam, [], cfg, estancias=[], eval_cutoff=900.0)
    assert res["pases"][0]["status"] == "PENDIENTE"
    res2 = correlate_pases(cam, [], cfg, estancias=[], eval_cutoff=2000.0)
    assert res2["pases"][0]["status"] == "FAIL"


def _write_report_inputs(root, pases_doc, db):
    import json
    import os
    data = os.path.join(root, "motor", "campania")
    os.makedirs(data, exist_ok=True)
    with open(os.path.join(data, "pases.json"), "w", encoding="utf-8") as fh:
        json.dump(pases_doc, fh)
    with open(os.path.join(data, "db_snapshot.json"), "w", encoding="utf-8") as fh:
        json.dump(db, fh)


def test_gate_recall_no_pasa_con_no_evaluable(tmp_path):
    """El gate del 100 % NO puede pasar si queda cualquier pase NO_EVALUABLE:
    falta de cobertura es falta de evidencia, nunca éxito."""
    from tools.campania.correlate import evaluate
    root = str(tmp_path)
    pases_doc = {"cameras": {"15": {
        "camera_id": "15",
        "coverage": [[0.0, 100.0]],   # solo cubre el primer pase
        "segmentos": {"grabados": 2, "analizados": 1, "pendientes": 1, "error": 0},
        "pases": [
            {"ts_ini": 10.0, "ts_fin": 12.0, "usable": True, "n_frames": 4},
            {"ts_ini": 500.0, "ts_fin": 502.0, "usable": True, "n_frames": 4},
        ],
    }}}
    db = {"generated_at": 1000.0,
          "estancias": [{"camara_id": "15", "persona_id": 1,
                         "fecha_ini": 10.5, "fecha_fin": 11.5}],
          "avistamientos": [], "cruces": [], "lineas": []}
    _write_report_inputs(root, pases_doc, db)
    cfg = CampaniaConfig(root=root, crossing_canvas=(750, 562),
                         crossing_margin_px=10.0, match_window_s=2.5,
                         crossing_window_s=3.0, eval_delay_s=0.0)
    informe = evaluate(cfg)
    cam = informe["cameras"]["15"]
    assert cam["recall"]["pass"] == 1
    assert cam["recall"]["no_evaluable"] == 1
    assert informe["gates"]["recall_100"] is False
    assert cam["segmentos"]["pendientes"] == 1
