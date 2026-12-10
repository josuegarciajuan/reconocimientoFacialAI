"""F0 — harness de replay determinista y con los números del estudio."""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from tools.eval_replay import replay  # noqa: E402

SNAPSHOT = "/tmp/opencode/rf-eval/2026-12-10/rows_sim.pkl"
FALLBACK = "/tmp/opencode/an/rows_sim.pkl"


def _snapshot():
    for p in (SNAPSHOT, FALLBACK):
        if os.path.isfile(p):
            return p
    pytest.skip("snapshot de estudio no disponible")


def test_snapshot_is_immutable_copy():
    p = _snapshot()
    if p != SNAPSHOT:
        pytest.skip("copia inmutable no disponible")
    sums = os.path.join(os.path.dirname(SNAPSHOT), "SHA256SUMS")
    assert os.path.isfile(sums)
    text = open(sums, encoding="utf-8").read()
    assert "rows_sim.pkl" in text


def test_replay_is_deterministic():
    p = _snapshot()
    rows = replay.load_rows(p)
    a = replay.run(rows, "production_actual")
    b = replay.run(rows, "production_actual")
    # La latencia depende de la máquina: el resto de métricas es determinista.
    a.pop("latency", None)
    b.pop("latency", None)
    assert a == b


def test_s0_face_only_matches_study():
    p = _snapshot()
    rows = replay.load_rows(p)
    r = replay.run(rows, "face_only")
    assert r["correct_face"] == 365
    assert r["ok_new"] == 20
    assert r["miss"] == 21
    assert r["duplicates_born"] == 5
    assert r["infiltrates"] == 0


def test_s1_production_no_new_infiltrates_no_new_duplicates():
    p = _snapshot()
    rows = replay.load_rows(p)
    r = replay.run(rows, "production_actual")
    # S1: +1 cascada, 5 duplicados, 20 sin unir, 0 infiltrados.
    assert r["correct_face"] == 365
    assert r["correct_cascade"] >= 1
    assert r["miss"] <= 20
    assert r["duplicates_born"] <= 5
    assert r["infiltrates"] == 0


def test_silhouette_no_longer_confirms():
    """Forzar disponibilidad de silueta ya NO crea los 2 infiltrados de S1b."""
    p = _snapshot()
    rows = replay.load_rows(p)
    r = replay.run(rows, "silhouette_forced")
    assert r["infiltrates"] == 0
    assert r["duplicates_born"] <= 5
