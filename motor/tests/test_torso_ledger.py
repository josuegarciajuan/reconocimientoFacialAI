"""F2 — torso y silueta se persisten en el ledger de evidencia."""
from __future__ import annotations

import numpy as np

from motor.core.identity_evidence import EvidenceStore


def test_ledger_guarda_y_decodifica_torso_y_silueta(tmp_path):
    ev = EvidenceStore(str(tmp_path), 1)
    emb = np.ones(4, dtype=np.float32)
    torso = np.ones(144, dtype=np.float32)
    sil = np.ones(12, dtype=np.float32)
    assert ev.add("A", ts=1.0, camera_id="19", side=60.0, embedding=emb,
                  torso=torso, sil=sil)
    ev.flush()
    rows = ev.entries("A")
    assert len(rows) == 1
    assert rows[0]["torso"].shape == (144,)
    assert rows[0]["sil"].shape == (12,)


def test_ledger_sin_apariencia_no_inventa_campos(tmp_path):
    ev = EvidenceStore(str(tmp_path), 1)
    ev.add("B", ts=1.0, camera_id="19", side=60.0,
           embedding=np.ones(4, dtype=np.float32))
    row = ev.entries("B")[0]
    assert "torso" not in row and "sil" not in row
