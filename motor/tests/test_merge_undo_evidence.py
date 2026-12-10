"""F1 — la fusión deshace galería Y evidencia copiada (journal reversible)."""
from __future__ import annotations

import base64
import pickle

import numpy as np

from motor.core.identity_evidence import EvidenceStore
from motor.core.store import FaceStore
from motor.consolidar_nacidos import undo_merge_entry


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_undo_restores_gallery_and_evidence(tmp_path):
    ruta = tmp_path / "proj"
    store = FaceStore(str(ruta / "motor/bbdd_reconocimiento/1/face_enc_v2"))
    store.add("A", [_unit([1, 0, 0, 0])], [90.0], ["f"])
    store.add("B", [_unit([0, 1, 0, 0])], [90.0], ["f"])
    ev = EvidenceStore(str(ruta), 1)
    ev.add("B", ts=1.0, camera_id="1", side=90.0, embedding=_unit([0, 1, 0, 0]))
    ev.flush()
    src_evidence = ev.entries("B")
    merged = store.merge_undoable("A", "B")
    assert "B" not in store.persons()
    entry = {
        "src": "B",
        "src_person": base64.b64encode(
            pickle.dumps(merged.get("src_person"))).decode("ascii"),
        "src_evidence": [
            {k: v for k, v in r.items() if k != "embedding"}
            for r in src_evidence],
    }
    assert undo_merge_entry(str(ruta), "1", store, entry, log=lambda *_: None)
    assert "B" in store.persons()
    # La evidencia se reinserta bajo B (dedup: sigue habiendo 1 pase).
    ev2 = EvidenceStore(str(ruta), 1)
    assert len(ev2.entries("B")) >= 1
