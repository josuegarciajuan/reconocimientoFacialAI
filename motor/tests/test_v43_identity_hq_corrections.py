"""V4.3 — identidad asistida por HQ y 4 correcciones de lógica (flags OFF)."""
from __future__ import annotations

import base64
import json
import os
import time
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import AutonomousIdentityService
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.store import FaceStore


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32) for k, v in encs.items()}

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))


def test_purity_quarantine_veto_no_cede_al_segundo(monkeypatch):
    store = _MiniStore({"A": [np.zeros(4), np.ones(4)],
                        "B": [np.zeros(4), np.ones(4)]})
    cfg = Config()
    cfg.purity_audit = True
    cfg.purity_quarantine = True
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    # Flag OFF: comportamiento histórico (A desaparece y B queda).
    cfg.purity_quarantine_veto = False
    out = svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert "A" not in out and "B" in out
    # Flag ON: A permanece y se marca como veto del top-1.
    cfg.purity_quarantine_veto = True
    out2 = svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert "A" in out2 and "B" in out2
    assert svc._purity_top_vetoed() is True


def _write_evidence(root, local, persons):
    d = os.path.join(root, "motor", "identity_evidence")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{local}.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "local_id": local, "persons": persons}, fh)
    import motor.consolidar_nacidos as cn
    cn._EVIDENCE_CACHE.clear()


def _emb_row(vec, side=60.0, cam="15", pose="frontal", ts=None):
    raw = np.asarray(vec, dtype=np.float32).tobytes()
    return {"ts": ts if ts is not None else time.time(), "side": side,
            "camera_id": cam, "pose": pose,
            "emb": base64.b64encode(raw).decode("ascii")}


def test_merge_side_moving_usa_lado_que_se_mueve(tmp_path):
    import motor.consolidar_nacidos as cn
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(_unit([1, 0, 0, 0]), side=20.0)],
        "D": [_emb_row(_unit([1, 0, 0, 0]), side=80.0)],
        "T": [_emb_row(_unit([0, 1, 0, 0]), side=60.0)],
    })
    cfg = Config()
    cfg.consolidate_min_face_side = 40.0
    cfg.merge_side_moving = False
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is True
    cfg.merge_side_moving = True
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is False
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "T", "D", cfg) is True


def test_merge_side_moving_sin_ledger_no_bloquea(tmp_path):
    """Instancia sin ledger (pipeline clásico): el lado móvil no es
    determinable; NO debe retener todas las fusiones (regresión ojos)."""
    import motor.consolidar_nacidos as cn
    cfg = Config()
    cfg.consolidate_min_face_side = 40.0
    cfg.merge_side_moving = True
    # Sin fichero de evidencia: se aplica el criterio histórico y no bloquea.
    assert cn._has_evidence_ledger(str(tmp_path), 1) is False
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is True
    # Con ledger, manda el lado de la observación que se mueve.
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(_unit([1, 0, 0, 0]), side=20.0)],
        "D": [_emb_row(_unit([1, 0, 0, 0]), side=80.0)],
    })
    assert cn._has_evidence_ledger(str(tmp_path), 1) is True
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is False


def test_requeue_active_encola_confirmadas_y_no_fusionadas(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    monkeypatch.setattr(
        cn, "_person_estados",
        lambda ruta: {"A": "confirmada", "B": "fusionada", "C": "tentativa"})
    out = cn.requeue_active(str(tmp_path), "1")
    assert sorted(out) == ["A", "C"]
    entries = cn._read_queue(str(tmp_path), "1")
    assert {e["cod"] for e in entries} == {"A", "C"}
    # Idempotente: no duplica entradas ya presentes.
    cn.requeue_active(str(tmp_path), "1")
    entries = cn._read_queue(str(tmp_path), "1")
    assert len(entries) == 2


def test_strong_neighbor_and_impure_dst_guard(tmp_path):
    import motor.consolidar_nacidos as cn
    v = _unit([1, 0, 0, 0])
    # V4.4 U04.04 + V4.6 F07/A08: el vecino fuerte exige apoyos INDEPENDIENTES
    # en origen Y destino (>=2 en cada lado) y sin contradicciones.
    # Un solo apoyo en origen NO basta (antes si).
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(v, side=90.0)],
    })
    cfg = Config()
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D", cfg) is False
    # Positivo: dos observaciones independientes compatibles en origen y dos
    # independientes compatibles en destino (sin contradiccion).
    va = _unit([1, 0.05, 0, 0])
    vb = _unit([1, -0.05, 0, 0])
    vd = _unit([1, 0.06, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(va, side=80.0), _emb_row(vb, side=85.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(vd, side=90.0)],
    })
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D", cfg) is True
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(v, side=90.0)],
    })
    # Una sola plantilla fuerte NO es evidencia de vecino suficiente.
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0)],
        "D": [_emb_row(v, side=80.0)],
    })
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D", cfg) is False
    # Distinto vecino → sin evidencia fuerte.
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(_unit([0, 1, 0, 0]), side=80.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(v, side=90.0)],
    })
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D", cfg) is False
    # Guarda en _merge_pair: destino impuro sin vecino fuerte retiene.
    cfg.merge_impure_dst_guard = True
    import motor.core.gallery_health as gh
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        store.add("S", [v], [50.0], ["f"], sources=["test"])
        logs = []
        ok = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=logs.append, cfg=cfg)
        assert ok is False
        assert any("RETENIDA" in l for l in logs)
        rl = tmp_path / "motor" / "logs" / "merges_retenidas.jsonl"
        assert rl.is_file() and "destino_impuro" in rl.read_text()
    finally:
        gh.purity_suspect = orig


def test_singleton_same_camera_pairs(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")],
        "C": [_emb_row(v, side=25.0, cam="16")],
    })
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    cfg = Config()
    cfg.merge_singleton_same_cam = True
    store = _MiniStore({"A": [v], "B": [v], "C": [v]})
    # V4.4 U04.05: sin historial de pases no se pueden verificar
    # contradicciones → se retiene (no se generan pares).
    assert cn._singleton_same_camera_pairs(
        store, cfg, str(tmp_path), 1, {"A", "B", "C"}, set()) == []
    # Con historial (sin coocurrencia) sí se generan los pares de misma cámara.
    rows = [{"ts": 1.0}]
    pairs = cn._singleton_same_camera_pairs(
        store, cfg, str(tmp_path), 1, {"A", "B", "C"}, set(), rows)
    assert ["A", "B"] in pairs
    assert not any("C" in p for p in pairs)


def test_template_bank_sin_corte_40_y_edad(tmp_path):
    from motor.core.template_bank import TemplateBank
    v = _unit([1, 0, 0, 0])
    old_ts = time.time() - 400 * 86400
    _write_evidence(str(tmp_path), 1, {
        "P": [
            _emb_row(v, side=20.0, ts=time.time()),
            _emb_row(_unit([0, 1, 0, 0]), side=60.0, ts=old_ts),
        ],
    })
    cfg = Config()
    tb = TemplateBank(str(tmp_path), 1, None, cfg)
    cfg.template_bank_min_side = 40.0
    assert len(tb._evidence_vectors("P")) == 1  # solo la de 60 px
    cfg.template_bank_min_side = 0.0
    assert len(tb._evidence_vectors("P")) == 2
    cfg.template_bank_max_age_d = 30.0
    rows = tb._evidence_vectors("P")
    assert len(rows) == 1  # la antigua queda fuera con corte de edad


def test_frame_candidate_roundtrip_hq_context():
    c = FrameCandidate(candidate_id="hq-1", event_id="e1", local_id=1,
                       camera_id="15", frame_idx=5, frame_ts=100.0,
                       bucket_idx=0, source="hq_confirm",
                       hq_context={"session_key": "1:15:7", "event_id": "e1"})
    d = c.to_dict()
    c2 = FrameCandidate.from_dict(d)
    assert c2.source == "hq_confirm" and c2.hq_context["session_key"] == "1:15:7"


def test_on_hq_frame_propaga_contexto_como_confirmacion(tmp_path):
    from motor.stream_runner import StreamRunner

    class _Buf:
        def push(self, *a, **k):
            pass

        def pin(self, *a, **k):
            pass

    class _Sup:
        def __init__(self):
            self.cand = None

        def submit(self, worker, cand):
            self.cand = cand
            return SimpleNamespace(value="accepted")

    class _Broker:
        def pending_by_camera(self):
            return {}

    class _Cfg:
        hq_identity_assist = True
        hq_assist_max_age_s = 10.0

    fake = SimpleNamespace(
        _runtime_for=lambda cam: SimpleNamespace(buffer=_Buf(), worker=None),
        broker=_Broker(), supervisor=_Sup(),
        _capture_cfg=lambda: _Cfg(),
        _hq_seq=0, _hq_counts=None,
    )
    ctx = {"session_key": "1:15:7", "event_id": "e1",
           "ts": time.time(), "camera_id": "15"}
    StreamRunner._on_hq_frame(fake, "15", 1, time.time(), b"jpg",
                              None, ctx)
    cand = fake.supervisor.cand
    assert cand is not None
    assert cand.source == "hq_confirm" and cand.event_id == "e1"
    assert cand.hq_context["session_key"] == "1:15:7"

    # Flag OFF (o sin contexto): sigue siendo el candidato hq clásico.
    fake.supervisor.cand = None
    fake._capture_cfg = lambda: SimpleNamespace(
        hq_identity_assist=False, hq_assist_max_age_s=10.0)
    StreamRunner._on_hq_frame(fake, "15", 1, time.time(), b"jpg", None, ctx)
    c2 = fake.supervisor.cand
    assert c2.source == "hq" and c2.event_id == "hq-15"


def test_flags_nuevos_activacion_v45():
    # V4.5 F09 + V4.6 F03: escalon 1 (integridad) y escalon 3 HQ DIRECTO
    # activados por defecto (global a todas las camaras); la ruta SOMBRA queda
    # retirada (shadow OFF), y la fusion retroactiva de singletons sigue OFF
    # (prohibida por el propietario).
    cfg = Config()
    assert cfg.hq_identity_assist is True
    assert cfg.purity_quarantine_veto is True
    assert cfg.merge_side_moving is True
    assert cfg.merge_impure_dst_guard is True
    assert cfg.merge_singleton_same_cam is False
    assert cfg.hq_assist_shadow is False
    assert cfg.template_bank_max_age_d == 0.0
    # El override OFF sigue funcionando (reversion por instancia).
    cfg.hq_identity_assist = False
    assert cfg.hq_identity_assist is False
