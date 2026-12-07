"""Tests de ``audit/oraculo_pases.py`` con datos sintéticos (sin modelos).

Cubren la agrupación pura de pases (IoU + hueco temporal + event_id), el cruce
con publicaciones, la resolución de rutas de frame del sidecar y los modos
degradados. La detección se inyecta con un analizador falso.
"""
from __future__ import annotations

import json
import os
import types

import cv2
import numpy as np

from motor.audit import oraculo_pases as op


def _det(ts, bbox=(10, 10, 60, 60), frame_idx=0, event_id="e1",
         camera_id="17", sharpness=100.0, score=0.9) -> dict:
    return {"event_id": event_id, "camera_id": camera_id, "ts": ts,
            "frame_idx": frame_idx, "bbox": bbox, "sharpness": sharpness,
            "det_score": score}


# ---------------------------------------------------------------------------
# Funciones puras
# ---------------------------------------------------------------------------


def test_iou_bbox():
    assert op.iou_bbox((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert op.iou_bbox((0, 0, 10, 10), (10, 10, 20, 20)) == 0.0
    assert 0.3 < op.iou_bbox((0, 0, 10, 10), (5, 0, 15, 10)) < 0.4


def test_agrupar_frames_consecutivos_en_un_pase():
    dets = [_det(0.0, frame_idx=0), _det(0.2, frame_idx=1, sharpness=50.0),
            _det(0.4, frame_idx=2, sharpness=120.0)]
    pases = op.agrupar_pases(dets, iou_min=0.3, max_gap_s=1.5)
    assert len(pases) == 1
    p = pases[0]
    assert p["frames_con_cara"] == 3
    assert p["n_detecciones"] == 3
    assert p["lado_max"] == 50.0
    assert p["nitidez"] == 120.0
    assert p["origen"] == "deteccion"


def test_agrupar_separa_por_hueco_temporal():
    dets = [_det(0.0), _det(3.0, frame_idx=1)]
    assert len(op.agrupar_pases(dets, max_gap_s=1.5)) == 2


def test_agrupar_no_cruza_event_id():
    dets = [_det(0.0, event_id="a"), _det(0.2, event_id="b", frame_idx=1)]
    pases = op.agrupar_pases(dets)
    assert len(pases) == 2
    assert {p["event_id"] for p in pases} == {"a", "b"}


def test_agrupar_separa_dos_caras_simultaneas():
    dets = [
        _det(0.0, bbox=(0, 0, 40, 40)),
        _det(0.0, bbox=(200, 0, 240, 40), frame_idx=0),
        _det(0.2, bbox=(0, 0, 40, 40), frame_idx=1),
        _det(0.2, bbox=(200, 0, 240, 40), frame_idx=1),
    ]
    pases = op.agrupar_pases(dets)
    assert len(pases) == 2
    assert sorted(p["frames_con_cara"] for p in pases) == [2, 2]


def test_agrupar_ignora_bbox_invalida():
    dets = [{"event_id": "e", "ts": 0, "bbox": None},
            {"event_id": "e", "ts": 0.1, "bbox": (5, 5, 4, 4)},
            _det(0.2)]
    assert len(op.agrupar_pases(dets)) == 1


def test_comparar_y_recall():
    pases = [{"event_id": "e1"}, {"event_id": "e2"}, {"event_id": "e3"}]
    c = op.comparar(pases, {"e1", "e3", "otro"})
    assert c == {"pases": 3, "pases_publicados": 2, "recall_pases": 0.667}
    assert op.comparar([], set())["recall_pases"] is None


# ---------------------------------------------------------------------------
# Rutas de frames del sidecar
# ---------------------------------------------------------------------------


def test_rutas_frames_acepta_lista_y_relativas(tmp_path):
    ruta = str(tmp_path)
    os.makedirs(os.path.join(ruta, "frames"))
    f = os.path.join(ruta, "frames", "0.jpg")
    with open(f, "wb") as fh:
        fh.write(b"x")
    meta = {"_path": os.path.join(ruta, "clip.json"),
            "frames": ["frames/0.jpg", "frames/no_existe.jpg"]}
    assert op.rutas_frames(meta, ruta) == [f]


def test_rutas_frames_con_frames_entero_no_aplica(tmp_path):
    meta = {"_path": os.path.join(str(tmp_path), "clip.json"), "frames": 30}
    assert op.rutas_frames(meta, str(tmp_path)) == []


# ---------------------------------------------------------------------------
# Informe: modo degradado y modo con detección inyectada
# ---------------------------------------------------------------------------


def _sidecar(ruta, cam, event_id, meta_extra=None):
    meta = {"clip_id": event_id, "event_id": event_id, "local_id": 1,
            "camera_id": cam, "frames": 2, "fps": 12,
            "created": 100.0, "reasons": ["face"]}
    meta.update(meta_extra or {})
    path = os.path.join(ruta, "motor", "stream_clips", "1", cam,
                        f"{event_id}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    return path


def _ledger(ruta, registros):
    path = os.path.join(ruta, "motor", "stream_published", "1.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in registros:
            fh.write(json.dumps(r) + "\n")


def test_reporte_solo_sidecar(tmp_path):
    ruta = str(tmp_path)
    _sidecar(ruta, "17", "e1")
    _sidecar(ruta, "17", "e2")
    _ledger(ruta, [{"event_id": "e1", "camera_id": "17", "verdict": "match"}])
    rep = op.construir_reporte(ruta, "1", analyze_fn=op.dummy_analyze)
    assert rep["modo"] == "solo_sidecar"
    assert rep["clips_con_frames"] == 0
    assert rep["clips_degradados"] == 2
    assert rep["total"] == {"pases": 2, "pases_publicados": 1,
                            "recall_pases": 0.5,
                            "lado_max_mediana": None,
                            "nitidez_mediana": None,
                            "frames_con_cara_mediana": None}
    assert rep["camaras"][0]["camera_id"] == "17"


def test_reporte_con_frames_y_deteccion_inyectada(tmp_path):
    ruta = str(tmp_path)
    frames_dir = os.path.join(ruta, "frames", "e1")
    os.makedirs(frames_dir)
    for i in range(3):
        img = np.full((80, 80, 3), 50 + i * 10, dtype=np.uint8)
        cv2.imwrite(os.path.join(frames_dir, f"{i}.jpg"), img)
    _sidecar(ruta, "17", "e1", {
        "frame_paths": [f"frames/e1/{i}.jpg" for i in range(3)]})
    _ledger(ruta, [{"event_id": "e1", "camera_id": "17", "verdict": "match"}])

    def analizador(_img):
        return [types.SimpleNamespace(bbox=(10, 10, 60, 60), det_score=0.9)]

    rep = op.construir_reporte(ruta, "1", analyze_fn=analizador,
                               max_gap_s=1.5, iou_min=0.3)
    assert rep["modo"] == "deteccion"
    assert rep["clips_con_frames"] == 1
    assert rep["clips_degradados"] == 0
    assert rep["total"]["pases"] == 1
    assert rep["total"]["pases_publicados"] == 1
    assert rep["total"]["recall_pases"] == 1.0
    pase = rep["pases"][0]
    assert pase["frames_con_cara"] == 3
    assert pase["lado_max"] == 50.0
    assert pase["nitidez"] is not None


def test_reporte_modo_mixto(tmp_path):
    ruta = str(tmp_path)
    frames_dir = os.path.join(ruta, "frames")
    os.makedirs(frames_dir)
    cv2.imwrite(os.path.join(frames_dir, "0.jpg"),
                np.full((40, 40, 3), 90, dtype=np.uint8))
    _sidecar(ruta, "17", "e1", {"frame_paths": ["frames/0.jpg"]})
    _sidecar(ruta, "18", "e2")  # sin frames -> degradado
    _ledger(ruta, [])

    def analizador(_img):
        return [types.SimpleNamespace(bbox=(0, 0, 20, 20), det_score=0.8)]

    rep = op.construir_reporte(ruta, "1", analyze_fn=analizador)
    assert rep["modo"] == "mixto"
    assert rep["clips_degradados"] == 1
    assert rep["total"]["pases"] == 2


def test_main_json(tmp_path, capsys):
    ruta = str(tmp_path)
    _sidecar(ruta, "17", "e1")
    assert op.main(["--ruta", ruta, "--local-id", "1", "--analyze", "none",
                    "--json"]) == 0
    salida = json.loads(capsys.readouterr().out)
    assert salida["modo"] == "solo_sidecar"
    assert salida["total"]["pases"] == 1


def test_main_texto_avisa_modo_degradado(tmp_path, capsys):
    ruta = str(tmp_path)
    _sidecar(ruta, "17", "e1")
    assert op.main(["--ruta", ruta, "--local-id", "1", "--analyze", "none"]) == 0
    out = capsys.readouterr().out
    assert "solo_sidecar" in out
    assert "AVISO" in out
    assert "TOTAL" in out
