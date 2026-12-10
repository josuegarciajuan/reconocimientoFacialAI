"""F4 — proyección métrica: entrenamiento, persistencia y fallback."""
from __future__ import annotations

import numpy as np

from motor.core.metric_projection import (Projection, scores_per_person,
                                          train_projection)


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def _pairs(seed=0):
    rng = np.random.RandomState(seed)
    base = _unit(rng.randn(16))
    pos = [(_unit(base + 0.01 * rng.randn(16)),
            _unit(base + 0.01 * rng.randn(16))) for _ in range(20)]
    neg = [(_unit(rng.randn(16)), _unit(rng.randn(16))) for _ in range(20)]
    return pos, neg


def test_projection_is_deterministic_and_persists(tmp_path):
    pos, neg = _pairs()
    a = train_projection(pos, neg, dim_out=8, epochs=20)
    b = train_projection(pos, neg, dim_out=8, epochs=20)
    assert np.allclose(a.matrix, b.matrix)
    p = tmp_path / "proj.json"
    a.save(str(p))
    loaded = Projection.load(str(p))
    assert loaded is not None
    v = _unit([1, 0, 0, 0] + [0] * 12)
    assert np.allclose(a.project(v), loaded.project(v), atol=1e-6)


def test_projection_fallback_with_wrong_dim():
    ver = Projection(np.eye(8, dtype=np.float32))
    v = np.ones(5, dtype=np.float32)
    assert ver.project(v).size == 5


def test_scores_per_person_uses_projection(tmp_path):
    class Store:
        def persons(self):
            return ["A", "B"]

        def person_encodings(self, cod):
            if cod == "A":
                return np.stack([_unit([1, 0, 0, 0])])
            return np.stack([_unit([0, 1, 0, 0])])

    proj = Projection(np.eye(4, dtype=np.float32))
    out = scores_per_person(_unit([1, 0, 0, 0]), Store(), proj, alpha=0.5)
    assert out["A"] > out["B"]
