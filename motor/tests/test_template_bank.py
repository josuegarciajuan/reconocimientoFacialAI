"""F2 — banco de plantillas galería ∪ evidencia (read-only, acotado)."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.identity_evidence import EvidenceStore
from motor.core.store import FaceStore
from motor.core.template_bank import TemplateBank


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def test_evidence_adds_templates_without_writing_gallery(tmp_path):
    ruta = tmp_path / "proj"
    store_path = ruta / "motor/bbdd_reconocimiento/1/face_enc_v2"
    store_path.parent.mkdir(parents=True)
    store = FaceStore(str(store_path))
    e1 = _unit([1.0, 0.0, 0.0, 0.0])
    e2 = _unit([0.0, 1.0, 0.0, 0.0])
    store.add("A", [e1], [90.0], ["f"])
    ev = EvidenceStore(str(ruta), 1)
    ev.add("A", ts=1.0, camera_id="1", side=90.0, pose="m45d", embedding=e2,
           kind="pass")
    ev.flush()
    cfg = Config()
    cfg.template_bank = "evidence"
    cfg.template_bank_max = 32
    bank = TemplateBank(str(ruta), 1, store, cfg)
    s_ev = bank.score(e2, "A")
    # La galería pura no ve e2; el banco sí (centroide galería+evidencia).
    assert s_ev is not None and s_ev > 0.0
    # No se ha escrito en la galería.
    assert len(store.person_encodings("A")) == 1
    # Tope por persona.
    cfg.template_bank_max = 1
    assert len(bank._evidence_vectors("A")) <= 1


def test_off_flag_disables_bank():
    from motor.core import template_bank as tb
    cfg = Config()
    cfg.template_bank = "off"
    assert tb.enabled(cfg) is False
