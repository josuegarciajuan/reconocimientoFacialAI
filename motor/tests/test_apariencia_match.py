"""Pista tentativa por apariencia (spec 50, Fase 5)."""
from __future__ import annotations

import numpy as np

from motor.core.apariencia_match import best_match


class _Store:
    def __init__(self, data):
        self.data = data

    def person_appearance(self, cod):
        return self.data.get(cod)


def _desc(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def test_match_unico_por_encima_del_umbral():
    d = _desc([1, 0, 0])
    store = _Store({
        "P1": {"desc": [d], "ts": [100.0], "src": ["x"]},
        "P2": {"desc": [_desc([0, 1, 0])], "ts": [100.0], "src": ["x"]},
    })
    cod, cos = best_match(d, store, ["P1", "P2"], min_cos=0.8,
                          max_age_s=0, now=100.0)
    assert cod == "P1" and cos > 0.99


def test_empate_no_devuelve_pista():
    d = _desc([1, 0, 0])
    store = _Store({
        "P1": {"desc": [d], "ts": [100.0], "src": ["x"]},
        "P2": {"desc": [d], "ts": [100.0], "src": ["x"]},
    })
    assert best_match(d, store, ["P1", "P2"], min_cos=0.8,
                      max_age_s=0, now=100.0) == (None, 0.0)


def test_evidencia_caducada_no_se_usa():
    d = _desc([1, 0, 0])
    store = _Store({"P1": {"desc": [d], "ts": [10.0], "src": ["x"]}})
    assert best_match(d, store, ["P1"], min_cos=0.8, max_age_s=120.0,
                      now=1000.0) == (None, 0.0)


def test_sin_descripcion_no_devuelve_nada():
    assert best_match(None, _Store({}), ["P1"]) == (None, 0.0)
