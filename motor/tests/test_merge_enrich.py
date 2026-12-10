"""Tests del enriquecimiento de galería al fusionar identidades (2026-12-10).

Al fusionar, los encodings que solo vivían en la evidencia de la fuente deben
pasar por la admisión e incorporarse a la galería del destino, para que el
centroide aprenda poses/ángulos nuevos. Antes solo cambiaban de dueño en el
ledger y el matcher en vivo no los veía.
"""
from __future__ import annotations

import base64
import json

import numpy as np
import pytest

import motor.consolidar_nacidos as cons
from motor.consolidar_nacidos import _merge_pair
from motor.core.config import Config
from motor.core.store import FaceStore

DIM = 64


def _unit(v) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def _basis(i: int) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    v[i] = 1.0
    return v


def _near(base: np.ndarray, amount: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = rng.standard_normal(DIM).astype(np.float32)
    return _unit(base + amount * _unit(noise))


def _store(tmp_path, encs: list[np.ndarray], cod: str = "A") -> FaceStore:
    store = FaceStore(str(tmp_path / "face_enc_v2"), max_per_person=400)
    if encs:
        store.add(cod, encs, [80.0] * len(encs), ["f"] * len(encs))
    return store


def _row(emb: np.ndarray, *, side: float, score: float, yaw: float = 0.0,
         pitch: float = 0.0, pose: str = "f") -> dict:
    return {
        "ts": 1.0, "camera_id": "19", "event_id": "e", "bbox": [0, 0, 10, 10],
        "side": side, "pose": pose, "yaw": yaw, "pitch": pitch,
        "score": score, "second": 0.0, "second_person": None,
        "emb": base64.b64encode(
            np.asarray(emb, dtype=np.float16).tobytes()).decode("ascii"),
        "kind": "pass",
    }


def _write_evidence(tmp_path, persons: dict, local="1") -> None:
    path = tmp_path / "motor" / "identity_evidence" / f"{local}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "local_id": 1,
                                "persons": persons}), encoding="utf-8")


def _journal(tmp_path) -> dict | None:
    base = tmp_path / "motor" / "backups"
    if not base.is_dir():
        return None
    for p in sorted(base.glob("*/journal.jsonl")):
        lines = p.read_text(encoding="utf-8").splitlines()
        if lines:
            return json.loads(lines[-1])
    return None


@pytest.fixture(autouse=True)
def _sin_bd(monkeypatch):
    monkeypatch.setattr(cons, "_merge_bd", lambda *a, **k: "ok")
    monkeypatch.setattr(cons, "_person_estados", lambda ruta: {})


def test_evidencia_frontal_entra_en_la_galeria_del_destino(tmp_path):
    """Ficha sin galería + evidencia frontal de 60 px: su encoding entra."""
    a = _basis(0)
    store = _store(tmp_path, [a])
    emb = _near(_basis(0), 0.35, seed=1)                 # cos < 0,97
    _write_evidence(tmp_path, {"B": [_row(emb, side=60.0, score=0.6)]})
    cfg = Config()
    assert _merge_pair(str(tmp_path), "1", store, "B", "A",
                       log=lambda *a: None, cfg=cfg) is True
    encs = store.person_encodings("A")
    assert encs is not None and len(encs) == 2
    j = _journal(tmp_path)
    assert j and j.get("gallery_added") == 1


def test_cara_pequena_no_entra_sin_match_seguro(tmp_path):
    """45 px con score bajo (< secure): por debajo de gallery_min_side (56)."""
    a = _basis(0)
    store = _store(tmp_path, [a])
    emb = _near(_basis(0), 0.35, seed=2)
    _write_evidence(tmp_path, {"B": [_row(emb, side=45.0, score=0.2)]})
    cfg = Config()
    _merge_pair(str(tmp_path), "1", store, "B", "A",
                log=lambda *a: None, cfg=cfg)
    encs = store.person_encodings("A")
    assert encs is not None and len(encs) == 1


def test_cara_pequena_con_match_seguro_si_entra(tmp_path):
    """El mismo lado 45 px pero con score seguro (>=0,45) sí se admite."""
    a = _basis(0)
    store = _store(tmp_path, [a])
    emb = _near(_basis(0), 0.35, seed=3)
    _write_evidence(tmp_path, {"B": [_row(emb, side=45.0, score=0.6)]})
    cfg = Config()
    _merge_pair(str(tmp_path), "1", store, "B", "A",
                log=lambda *a: None, cfg=cfg)
    encs = store.person_encodings("A")
    assert encs is not None and len(encs) == 2


def test_duplicado_casi_identico_no_entra(tmp_path):
    """Evidencia idéntica a la galería (cos ~1 > dup_cosine): no duplica."""
    a = _basis(0)
    store = _store(tmp_path, [a])
    _write_evidence(tmp_path, {"B": [_row(_basis(0), side=70.0, score=0.9)]})
    cfg = Config()
    _merge_pair(str(tmp_path), "1", store, "B", "A",
                log=lambda *a: None, cfg=cfg)
    assert len(store.person_encodings("A")) == 1


def test_tope_de_encodings_respetado(tmp_path):
    """La galería no pasa de identity_max_encodings por esta vía."""
    base = _basis(0)
    encs = [_near(base, 0.35, seed=10 + i) for i in range(59)]
    store = _store(tmp_path, encs)
    rows = [_row(_near(base, 0.35, seed=200 + i), side=70.0, score=0.7)
            for i in range(3)]
    _write_evidence(tmp_path, {"B": rows})
    cfg = Config()
    cfg.identity_max_encodings = 60
    _merge_pair(str(tmp_path), "1", store, "B", "A",
                log=lambda *a: None, cfg=cfg)
    assert len(store.person_encodings("A")) == 60


def test_perfil_extremo_no_entra(tmp_path):
    """|yaw| por encima del límite de match no contamina la galería."""
    a = _basis(0)
    store = _store(tmp_path, [a])
    emb = _near(_basis(0), 0.35, seed=4)
    _write_evidence(tmp_path, {"B": [_row(emb, side=70.0, score=0.7,
                                          yaw=75.0, pitch=10.0)]})
    cfg = Config()
    _merge_pair(str(tmp_path), "1", store, "B", "A",
                log=lambda *a: None, cfg=cfg)
    assert len(store.person_encodings("A")) == 1
