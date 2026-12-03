"""Tests del auditor read-only de nacimientos (motor/audit/analizar_nacimientos)."""
from __future__ import annotations

import numpy as np

from motor.audit.analizar_nacimientos import (
    MATCH_MARGIN,
    MATCH_SECURE,
    NEW,
    analyze,
    classify,
    load_store,
)


def _unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def test_classify_bands():
    assert classify(0.60, 0.10, match=0.40, secure=0.52, margin=0.05) == MATCH_SECURE
    assert classify(0.45, 0.10, match=0.40, secure=0.52, margin=0.05) == MATCH_MARGIN
    assert classify(0.45, 0.43, match=0.40, secure=0.52, margin=0.05) == "uncertain"
    assert classify(0.20, 0.10, match=0.40, secure=0.52, margin=0.05) == NEW


def test_analyze_counts_births_that_should_have_matched():
    persons = {
        # 1ª persona: bootstrap.
        "P1": {"encodings": [_unit(1, 0, 0)], "quality": [100.0], "added_at": [1.0]},
        # Casi idéntica a P1: debió ser match seguro.
        "P2": {"encodings": [_unit(1, 0.05, 0)], "quality": [90.0], "added_at": [2.0]},
        # Persona distinta: nacimiento legítimo.
        "P3": {"encodings": [_unit(0, 1, 0)], "quality": [80.0], "added_at": [3.0]},
    }
    rep = analyze(persons)
    assert rep.persons == 3
    assert rep.encodings == 3
    assert rep.verdicts.get("bootstrap") == 1
    assert rep.verdicts.get(MATCH_SECURE) == 1
    assert rep.verdicts.get(NEW) == 1
    assert rep.one_encoding_persons == 3
    assert rep.sharpness["p50"] == 90.0


def test_load_store_reads_persons_wrapper(tmp_path):
    import pickle

    path = tmp_path / "face_enc_v2"
    with open(path, "wb") as fh:
        pickle.dump({"version": 4, "persons": {"P1": {"encodings": []}}}, fh)
    persons = load_store(str(path))
    assert list(persons) == ["P1"]
    # Solo lectura: no se crea el fichero de lock del store.
    assert not (tmp_path / "face_enc_v2.lock").exists()
