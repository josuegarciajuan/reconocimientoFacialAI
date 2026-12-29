"""Re-evaluación periódica de `sin_rostro` con cara (motor/audit/reevaluar)."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import numpy as np

from motor.audit.reevaluar_sin_rostro import (
    cargar_galeria,
    listar_candidatos,
    motivo_pendiente,
    puntuar,
    reevaluar,
)


def _side(**kw):
    base = {
        "clave": "g1:1:17:22", "estado": "sin_rostro", "n_caras": 1,
        "reason": "accumulating:1", "evidence_state": "PENDING_CONSENSUS",
        "camera_id": "17", "ts_ini": time.time(), "mejor_lado_px": 60.0,
        "foto_id": "abc",
    }
    base.update(kw)
    return base


def _escribir(tmp_path, foto_id, side):
    d = tmp_path / "motor" / "avist_sidecar" / "1"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{foto_id}.json").write_text(json.dumps(side), encoding="utf-8")
    cp = tmp_path / "admin" / "caras_procesadas"
    cp.mkdir(parents=True, exist_ok=True)
    (cp / f"{foto_id}.jpg").write_bytes(b"jpg")


def test_motivo_pendiente_filtra_los_que_no_son_cara():
    assert motivo_pendiente({"reason": "accumulating:1"}) is True
    assert motivo_pendiente({"reason": "purity_quarantine_veto"}) is True
    assert motivo_pendiente({"reason": "low_faceness_pending_improvement"}) is True
    assert motivo_pendiente({"evidence_state": "PENDING_CONSENSUS"}) is True
    assert motivo_pendiente({"reason": "sin_cara"}) is False
    assert motivo_pendiente({"reason": "low_det_score",
                             "evidence_state": "REJECTED_NON_FACE"}) is False


def test_listar_candidatos_solo_caras_reales_y_grandes(tmp_path):
    _escribir(tmp_path, 1, _side())
    _escribir(tmp_path, 2, _side(clave="c2", n_caras=0, reason="sin_cara",
                                 evidence_state="REJECTED_NON_FACE"))
    _escribir(tmp_path, 3, _side(clave="c3", mejor_lado_px=10.0))
    _escribir(tmp_path, 4, _side(clave="c4", reason="low_det_score",
                                 evidence_state="REJECTED_NON_FACE"))
    cands = listar_candidatos(str(tmp_path), "1", since="-48h")
    assert [c["_foto_db_id"] for c in cands] == [1]
    assert cands[0]["_clave"] == "g1:1:17:22"


def test_listar_candidatos_deduplica_por_clave(tmp_path):
    """Dos fotos del mismo avistamiento -> una sola propuesta (la de mayor lado)."""
    _escribir(tmp_path, 30, _side(clave="k30", mejor_lado_px=50))
    _escribir(tmp_path, 31, _side(clave="k30", mejor_lado_px=90))
    cands = listar_candidatos(str(tmp_path), "1", since="-48h")
    assert len(cands) == 1
    assert cands[0]["_foto_db_id"] == 31


def _face(embedding):
    return SimpleNamespace(embedding=np.asarray(embedding, dtype=np.float32),
                           det_score=0.9)


def test_puntuar_mejor_coseno_por_persona():
    gal = {"P1": np.asarray([[1.0, 0.0, 0.0]]),
           "P2": np.asarray([[0.0, 1.0, 0.0]])}
    scores = puntuar(np.asarray([0.9, 0.1, 0.0], dtype=np.float32), gal)
    assert scores and scores[0][1] == "P1"
    assert abs(scores[0][0] - 0.9939) < 0.01


def test_reevaluar_ignora_los_ya_resueltos_en_bd(tmp_path):
    """El sidecar archivado es un retrato viejo: si la BD ya lo tiene asignado
    (la sesión se resolvió después), no se re-propone."""
    _escribir(tmp_path, 20, _side(clave="k20"))
    _escribir(tmp_path, 21, _side(clave="k21"))
    gal = {"P1": np.asarray([[1.0, 0.0, 0.0]])}
    estados = {"k20": "asignado", "k21": "sin_rostro"}
    rep = reevaluar(str(tmp_path), "1", since="-48h", min_side=24,
                    galeria=gal, estado_fn=lambda c: estados.get(c, ""),
                    leer_fn=lambda p: object(),
                    analyze_fn=lambda img, d, m: [_face([1.0, 0.0, 0.0])])
    assert rep["ya_resueltos"] == 1
    assert [p["clave"] for p in rep["propuestas"]] == ["k21"]


def test_reevaluar_propone_match_seguro(tmp_path):
    _escribir(tmp_path, 10, _side(clave="k10"))
    gal = {"P1": np.asarray([[1.0, 0.0, 0.0]]),
           "P2": np.asarray([[0.0, 1.0, 0.0]])}
    rep = reevaluar(str(tmp_path), "1", since="-48h", min_side=24,
                    galeria=gal, estado_fn=lambda c: "",
                    leer_fn=lambda p: object(),
                    analyze_fn=lambda img, d, m: [_face([1.0, 0.0, 0.0])])
    assert len(rep["propuestas"]) == 1
    assert rep["propuestas"][0]["persona_cod"] == "P1"
    assert rep["aplicadas"] == 0          # dry-run no aplica


def test_reevaluar_exige_margen(tmp_path):
    _escribir(tmp_path, 11, _side(clave="k11"))
    gal = {"P1": np.asarray([[1.0, 0.0, 0.0]]),
           "P2": np.asarray([[0.999, 0.04, 0.0]]) / 1.0}
    rep = reevaluar(str(tmp_path), "1", since="-48h", min_side=24,
                    galeria=gal, margin=0.07, estado_fn=lambda c: "",
                    leer_fn=lambda p: object(),
                    analyze_fn=lambda img, d, m: [_face([1.0, 0.0, 0.0])])
    assert rep["propuestas"] == []


def test_reevaluar_aplica_si_no_es_dry_run(tmp_path):
    _escribir(tmp_path, 12, _side(clave="k12"))
    gal = {"P1": np.asarray([[1.0, 0.0, 0.0]])}
    llamado = {}

    def aplicar(propuestas, ruta, local):
        llamado["n"] = len(propuestas)
        return {"aplicadas": len(propuestas), "errores": 0}

    rep = reevaluar(str(tmp_path), "1", since="-48h", min_side=24,
                    galeria=gal, dry_run=False, aplicar_fn=aplicar, estado_fn=lambda c: "",
                    leer_fn=lambda p: object(),
                    analyze_fn=lambda img, d, m: [_face([1.0, 0.0, 0.0])])
    assert llamado["n"] == 1 and rep["aplicadas"] == 1


def test_normalizar_since_acepta_relativo_negativo():
    from motor.audit.reevaluar_sin_rostro import _normalizar_since
    assert _normalizar_since(["--since", "-48h"]) == ["--since=-48h"]
    assert _normalizar_since(["--since", "1720000000"]) == ["--since", "1720000000"]


def test_galeria_inexistente_no_rompe(tmp_path):
    assert cargar_galeria(str(tmp_path), "1") == {}
