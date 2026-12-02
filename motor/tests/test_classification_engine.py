"""Tests del motor de decisión de identidad."""
from __future__ import annotations

import numpy as np

from motor.core.classification_engine import (
    ClassificationEngine,
    DecisionInput,
    aggregate_scores,
    debe_crear_identidad,
)
from motor.core.config import Config
from motor.core.matching import MatchResult


def _unit(v) -> np.ndarray:
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


E0 = _unit([1, 0, 0, 0])
E1 = _unit([0, 1, 0, 0])
E2 = _unit([0, 0, 0, 1])


class FakeStore:
    def __init__(self, vecs):
        self._v = vecs

    def persons(self):
        return list(self._v)

    def person(self, cod):
        encs = self._v[cod]
        return {"encodings": [list(map(float, row)) for row in encs],
                "poses": [None] * len(encs)}

    def person_encodings(self, cod):
        return self._v[cod]


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.zones_enabled = False
    cfg.face_score_mode = "max"
    cfg.cascade_enabled = False
    cfg.secure_threshold = 0.55
    cfg.match_threshold = 0.48
    cfg.margin = 0.07
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_low_quality_is_uncertain_never_match():
    store = FakeStore({"P1": np.asarray([E0])})
    d = ClassificationEngine(store, _cfg()).decide(DecisionInput(
        embeddings=[E0], low_quality=True, exact_persons=("P1",), best_exact=0.99))
    assert d.result.verdict == "uncertain"
    assert d.result.person is None
    assert d.result.confidence == 0.0
    assert "P1" in d.face_scores


def test_exact_single_person_is_direct_match():
    store = FakeStore({"P1": np.asarray([E0])})
    d = ClassificationEngine(store, _cfg()).decide(DecisionInput(
        embeddings=[E0], exact_persons=("P1",), best_exact=0.999))
    assert d.result.verdict == "match"
    assert d.result.person == "P1"
    assert d.result.confidence == 1.0
    assert d.result.candidates == ["P1"]


def test_default_strong_match():
    store = FakeStore({"P1": np.asarray([E0]), "P2": np.asarray([E1])})
    d = ClassificationEngine(store, _cfg()).decide(DecisionInput(embeddings=[E0]))
    assert d.result.verdict == "match"
    assert d.result.person == "P1"
    assert d.face_scores["P1"] > d.face_scores["P2"]


def test_default_unknown_is_new():
    store = FakeStore({"P1": np.asarray([E0])})
    d = ClassificationEngine(store, _cfg()).decide(DecisionInput(embeddings=[E2]))
    assert d.result.verdict == "new"
    assert d.result.person is None


def test_cascade_runner_is_used():
    store = FakeStore({"P1": np.asarray([E0])})
    cfg = _cfg(cascade_enabled=True)
    calls = []

    def runner():
        calls.append(1)
        return MatchResult(verdict="match", person="PX", best_score=0.9), {"PX": 0.9}

    d = ClassificationEngine(store, cfg).decide(DecisionInput(
        embeddings=[E0], cascade_runner=runner))
    assert calls == [1]
    assert d.result.person == "PX"
    assert d.face_scores == {"PX": 0.9}


def test_aggregate_scores_uses_max_across_faces():
    store = FakeStore({"P1": np.asarray([E0])})
    cfg = _cfg()
    scores = aggregate_scores([E0, np.asarray(_unit([0.9, 0.1, 0, 0]))], store, cfg, None)
    assert scores["P1"] > 0.98


def test_debe_crear_identidad_branches():
    cfg = _cfg(autoenroll_new=False)
    assert debe_crear_identidad("match", "P1", cfg) is True
    assert debe_crear_identidad("new", None, cfg) is False
    assert debe_crear_identidad("new", None, cfg, hay_galeria=False) is True
    assert debe_crear_identidad("match", "P1", cfg, low_quality=True) is False
    cfg.autoenroll_new = True
    assert debe_crear_identidad("uncertain", None, cfg) is True


def test_clasificador_reexports_guard():
    from motor.clasificador import debe_crear_identidad as legacy
    assert legacy("match", "P1", _cfg()) is True
