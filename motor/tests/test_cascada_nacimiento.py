"""Escalera previa al nacimiento y umbrales de la escala centroide (spec 34)."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

from motor.core.config import Config
from motor.core.identity_service import (
    MATCH,
    PROVISIONAL,
    IdentityDecision,
)
from motor.core.matching import LayerScore
from motor.core.stream_cascade import StreamCascade
from motor.stream_inference_worker import InferenceWorker


class _Cascade(StreamCascade):
    """Capas locales sintéticas por candidato."""

    def __init__(self, cfg, layers):
        super().__init__(store=None, cfg=cfg, ruta="/nonexistent", local_id=1)
        self._layers = layers
        self.openai_called = False

    def _torso_provider(self, query_desc):
        return lambda cod: self._layers.get(cod, {}).get("torso")

    def _silueta_provider(self, query_sil):
        return lambda cod: self._layers.get(cod, {}).get("silueta")

    def _vlm_provider(self, query_crop_path, tmpdir):
        return lambda cod: self._layers.get(cod, {}).get("vlm")

    def _openai_provider(self, query_crop_path):  # pragma: no cover
        self.openai_called = True
        return lambda cod: LayerScore(available=False)


def _cfg(**kw):
    cfg = Config()
    cfg.stream_torso_enabled = True
    cfg.vlm_enabled = True
    cfg.stream_vlm_inline = True
    cfg.silueta_enabled = True
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _ok(score=0.8, conf=0.9):
    return LayerScore(score=score, confidence=conf, available=True)


def _bad():
    return LayerScore(score=0.05, confidence=0.95, available=True)


def test_defaults_match_benchmark():
    cfg = Config()
    assert cfg.centroid_match_threshold == 0.32
    assert cfg.centroid_margin == 0.08
    assert cfg.centroid_secure_threshold >= cfg.centroid_match_threshold + 0.03
    assert cfg.stream_cascade_birth == "active"


def test_torso_confirms_gray_band_but_not_low_band():
    # Banda gris [match, secure): UNA capa independiente (torso) confirma.
    cfg = _cfg()
    c = _Cascade(cfg, {"PACO": {"torso": _ok(), "vlm": _ok()}})
    r = c.birth_check(scores={"PACO": 0.34, "OTRO": 0.02}, pose_label="m45d",
                      sharpness=80.0)
    assert r["person"] == "PACO" and not r["ambiguous"]
    assert [x["person"] for x in r["candidates"]] == ["PACO"]  # OTRO < suelo
    # Banda baja (< match): la silueta ya no confirma y el torso solo no basta.
    r2 = c.birth_check(scores={"PACO": 0.27}, pose_label="m45d", sharpness=80.0)
    assert r2["person"] is None


def test_face_alone_never_assigns():
    c = _Cascade(_cfg(), {})
    r = c.birth_check(scores={"PACO": 0.27}, pose_label="m45d", sharpness=80.0)
    assert r["person"] is None


def test_single_layer_is_not_enough():
    c = _Cascade(_cfg(), {"PACO": {"torso": _ok()}})
    r = c.birth_check(scores={"PACO": 0.27}, pose_label="m45d", sharpness=80.0)
    assert r["person"] is None


def test_strong_contrary_evidence_blocks():
    c = _Cascade(_cfg(), {"PACO": {"torso": _bad(), "vlm": _bad()}})
    r = c.birth_check(scores={"PACO": 0.27}, pose_label="m45d", sharpness=80.0)
    assert r["person"] is None


def test_two_matching_candidates_are_ambiguous():
    lay = {"torso": _ok(), "vlm": _ok()}
    c = _Cascade(_cfg(), {"A": lay, "B": lay})
    r = c.birth_check(scores={"A": 0.28, "B": 0.27}, pose_label="m45d",
                      sharpness=80.0)
    # Ni dos candidatos con una sola capa deciden: no hay asignación.
    assert r["person"] is None


def test_below_floor_is_ignored_and_openai_never_used():
    c = _Cascade(_cfg(openai_enabled=True), {"A": {"torso": _ok(), "vlm": _ok()}})
    r = c.birth_check(scores={"A": 0.10}, pose_label="m45d", sharpness=80.0)
    assert r["person"] is None and r["candidates"] == []
    assert c.openai_called is False


def test_cascade_disabled_returns_nothing():
    c = _Cascade(_cfg(stream_cascade=False), {"A": {"torso": _ok(), "vlm": _ok()}})
    assert c.birth_check(scores={"A": 0.28}, pose_label="m45d",
                         sharpness=80.0)["person"] is None


# -- integración con el worker -------------------------------------------------

class _Identity:
    def __init__(self):
        self.calls = []

    @contextlib.contextmanager
    def usar_camara(self, cam):
        yield

    def _score(self, obs):
        return SimpleNamespace(scores={"PACO": 0.34})

    def revert_provisional(self, key, person):
        self.calls.append(("revert", key, person))

    def confirm_profile_session(self, key, person):
        self.calls.append(("confirm", key, person))


def _worker(tmp_path, mode, layers):
    w = InferenceWorker.__new__(InferenceWorker)
    w.cfg = _cfg(stream_cascade_birth=mode)
    w.identity = _Identity()
    w.cascade = _Cascade(w.cfg, layers)
    w.review_root = str(tmp_path)
    w.local_id = 1
    w.clock = lambda: 1000.0
    w.birth_checked = w.birth_would_assign = 0
    w.birth_ambiguous = w.birth_assigned = 0
    return w


def _decision():
    return IdentityDecision(PROVISIONAL, "new", person="NUEVA", session_key="s",
                            observations=2)


def _obs():
    return SimpleNamespace(sharpness=80.0, embedding=[0.0])


def _run(w):
    return w._birth_cascade(_decision(), _obs(), None, SimpleNamespace(), None,
                            "19", "s", None, "m45d")


def test_shadow_logs_but_does_not_change_decision(tmp_path):
    w = _worker(tmp_path, "shadow", {"PACO": {"torso": _ok(), "vlm": _ok()}})
    d = _run(w)
    assert d.action == PROVISIONAL and d.person == "NUEVA"
    assert w.birth_checked == 1 and w.birth_would_assign == 1
    assert w.birth_assigned == 0 and w.identity.calls == []
    row = json.loads((tmp_path / "motor/stream_published/cascade_birth_1.jsonl")
                     .read_text().splitlines()[0])
    assert row["assign"] == "PACO" and row["mode"] == "shadow"


def test_active_converts_birth_into_match(tmp_path):
    w = _worker(tmp_path, "active", {"PACO": {"torso": _ok(), "vlm": _ok()}})
    d = _run(w)
    assert d.action == MATCH and d.person == "PACO"
    assert d.reason == "match_cascade_birth" and d.candidates == []
    assert w.identity.calls == [("revert", "s", "NUEVA"), ("confirm", "s", "PACO")]
    assert w.birth_assigned == 1


def test_active_without_confirmation_lets_it_be_born(tmp_path):
    w = _worker(tmp_path, "active", {})
    d = _run(w)
    assert d.action == PROVISIONAL and d.person == "NUEVA"
    assert w.identity.calls == []


def test_off_does_nothing(tmp_path):
    w = _worker(tmp_path, "off", {"PACO": {"torso": _ok(), "vlm": _ok()}})
    assert _run(w).action == PROVISIONAL
    assert w.birth_checked == 0
