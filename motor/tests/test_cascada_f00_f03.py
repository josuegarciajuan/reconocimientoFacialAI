"""Auditoría ejecutable de F0-F3 (Spec 08): configuración, torso, uncertain y fusión.

Los tests son deterministas: no requieren Ollama, OpenAI, red, credenciales ni
modelos. Solo ejercitan las funciones puras y la persistencia local en tmp_path.
"""
from __future__ import annotations

import pickle

import numpy as np
import pytest

from motor.clasificador import _store_add, puede_enriquecer_uncertain
from motor.core.appearance import (Appearance, layer_score, torso_descriptor)
from motor.core.config import Config
from motor.core.fusion import _weights, fuse
from motor.core.matching import LayerScore, MatchResult
from motor.core.model import Face
from motor.core.store import SCHEMA, VERSION, FaceStore
from motor.procesa_video import torso_bbox


# ---------------------------------------------------------------------------
# F00 — configuración segura, modelo VLM y contexto mínimo
# ---------------------------------------------------------------------------

def test_config_contrato_priors_y_cascada_off_por_defecto():
    cfg = Config()
    assert cfg.w_cara == pytest.approx(0.60)
    assert cfg.w_torso == pytest.approx(0.15)
    assert cfg.w_llm == pytest.approx(0.25)
    # Fases nuevas: la ruta de decisión no cambia hasta activarlas explícitamente.
    assert cfg.cascade_enabled is False
    assert cfg.torso_enabled is False
    assert cfg.vlm_enabled is False
    assert cfg.openai_enabled is False
    assert cfg.external_provider_allowed is False
    # F2/F3 se mantienen en su valor documentado (spec 12), no inventado aquí.
    assert cfg.zones_enabled is True
    assert cfg.feedback_enabled is True
    assert cfg.calibration_enabled is True


def test_from_env_vlm_model_configurable_y_ctx_minimo_4096(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_VLM_MODEL=qwen2.5vl:7b\n"
        "RF_VLM_NUM_CTX=1024\n"
        "RF_CASCADE_ENABLED=1\n"
        "RF_ZONES_ENABLED=0\n"
        "RF_FEEDBACK_ENABLED=0\n"
        "RF_CALIBRATION_ENABLED=0\n",
        encoding="utf-8",
    )
    cfg = Config.from_env(str(tmp_path))
    assert cfg.vlm_model == "qwen2.5vl:7b"
    assert cfg.vlm_num_ctx == 4096          # el .env no puede bajar del contrato
    assert cfg.cascade_enabled is True
    assert cfg.zones_enabled is False
    assert cfg.feedback_enabled is False
    assert cfg.calibration_enabled is False


def test_env_example_no_activa_fases_ni_contiene_secretos():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    env = {}
    for line in (root / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.split("#", 1)[0].strip().strip('"').strip("'")
    assert env["RF_CASCADE_ENABLED"] == "0"
    assert env["RF_TORSO_ENABLED"] == "0"
    assert env["RF_VLM_ENABLED"] == "0"
    assert env["RF_OPENAI_ENABLED"] == "0"
    assert env["RF_EXTERNAL_PROVIDER_ALLOWED"] == "0"
    assert env["RF_VLM_MODEL"] == "qwen2.5vl:3b"
    assert int(env["RF_VLM_NUM_CTX"]) >= 4096
    assert env["RF_LLM_API_KEY"] == ""


def test_smoke_llm_valida_json_sin_red():
    from motor.scripts.smoke_llm import _valid
    assert _valid({"probability_same": 0.9, "confidence": 0.8,
                   "reasoning": "ok", "skip": False})
    assert not _valid({"probability_same": 1.2, "confidence": 0.8,
                       "reasoning": "ok", "skip": False})
    assert not _valid({"probability_same": 0.5})


# ---------------------------------------------------------------------------
# F01 — torso: crop válido, señal ausente y persistencia compatible
# ---------------------------------------------------------------------------

def test_torso_invalido_es_sin_senal_no_score_cero():
    img = np.zeros((40, 40, 3), dtype=np.uint8)
    desc = torso_descriptor(img, (0, 0, 2, 2))       # bbox degenerado
    assert desc.shape == (144,)
    assert not np.any(desc)                         # sin información

    gal = [Appearance(torso_descriptor(
        np.full((128, 64, 3), 120, dtype=np.uint8), (0, 0, 64, 128)), ts=1.0)]
    s, c, available = layer_score(desc, gal, now=1.0, ttl_days=30.0)
    assert (s, c, available) == (0.0, 0.0, False)


def test_torso_bbox_sin_cuerpo_visible_es_none():
    cfg = Config()

    class _Face:
        bbox = (0, 0, 40, 40)

    # Cara pegada al borde inferior: no hay torso dentro del frame.
    assert torso_bbox(_Face(), 100, 45, cfg) is None
    # bbox degenerado
    class _Bad:
        bbox = (10, 10, 10, 10)
    assert torso_bbox(_Bad(), 100, 100, cfg) is None


def test_store_persona_legacy_sin_apariencia_sigue_leyendo_y_admite(tmp_path):
    path = str(tmp_path / "face_enc_v2")
    emb = np.zeros(512, dtype=np.float32)
    emb[0] = 1.0
    legacy = {
        "schema": SCHEMA, "version": VERSION,
        "persons": {"A": {"encodings": [emb], "quality": [80.0],
                          "poses": ["f"], "added_at": [1.0],
                          "sources": [None], "sil": [None]}},
    }
    with open(path, "wb") as fh:
        pickle.dump(legacy, fh)

    store = FaceStore(path)
    assert store.count("A") == 1
    assert store.person_appearance("A") is None
    store.add_appearance("A", np.full(144, 0.01, dtype=np.float32),
                         ts=2.0, src="torso.jpg")
    assert store.count("A") == 1                       # no toca los encodings
    ap = store.person_appearance("A")
    assert ap["ts"] == [2.0] and ap["src"] == ["torso.jpg"]


# ---------------------------------------------------------------------------
# F02 — enriquecimiento seguro de uncertain (sin confirmar identidad)
# ---------------------------------------------------------------------------

def _result_uncertain(**over):
    base = dict(
        verdict="uncertain", person="A", best_score=0.52, second_score=0.40,
        candidates=["A", "B"],
        layer_scores={"cara": LayerScore(score=0.52, confidence=0.80)},
    )
    base.update(over)
    return MatchResult(**base)


def _cfg_f2(**over):
    base = dict(cascade_enabled=True, zones_enabled=True,
                match_threshold=0.48, early_exit_min_margin=0.09)
    base.update(over)
    return Config(**base)


def test_uncertain_con_evidencia_suficiente_puede_enriquecer():
    assert puede_enriquecer_uncertain(_result_uncertain(), _cfg_f2()) is True


@pytest.mark.parametrize("kwargs", [
    {"cascade_enabled": False},
    {"zones_enabled": False},
])
def test_flags_off_no_enriquecen(kwargs):
    assert puede_enriquecer_uncertain(_result_uncertain(), _cfg_f2(**kwargs)) is False


def test_uncertain_baja_calidad_no_enriquece():
    assert puede_enriquecer_uncertain(
        _result_uncertain(), _cfg_f2(), low_quality=True) is False


def test_uncertain_sin_persona_no_enriquece():
    assert puede_enriquecer_uncertain(
        _result_uncertain(person=None), _cfg_f2()) is False


def test_uncertain_por_debajo_de_match_no_enriquece():
    assert puede_enriquecer_uncertain(
        _result_uncertain(best_score=0.47, second_score=0.30),
        _cfg_f2()) is False


def test_uncertain_con_dos_personas_ambiguas_no_enriquece():
    # Dos personas presentes y muy parecidas: la evidencia no separa -> revisión.
    assert puede_enriquecer_uncertain(
        _result_uncertain(best_score=0.52, second_score=0.50),
        _cfg_f2()) is False


def test_uncertain_sin_capa_cara_fiable_no_enriquece():
    assert puede_enriquecer_uncertain(
        _result_uncertain(layer_scores={"cara": LayerScore(available=False)}),
        _cfg_f2()) is False


def test_enriquecimiento_usa_admision_por_cara(tmp_path):
    """Aunque la guarda autorice, el encoding ajeno no entra en la galería."""
    cfg = Config(admission_cosine=0.48, admission_margin=0.05,
                 zones_enabled=False)
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    base = np.zeros(512, dtype=np.float32)
    base[0] = 1.0
    store.add("A", [base], [90.0], ["f"])

    genuine = base.copy()
    impostor = base.copy()
    impostor[0] = 0.0
    impostor[1] = 1.0

    def _face(emb):
        return Face(bbox=(0, 0, 120, 120), det_score=0.99,
                    embedding=emb, pose=(0.0, 0.0, 0.0))

    battery = [{"img": np.zeros((150, 150, 3), dtype=np.uint8),
                "faces": [_face(genuine), _face(impostor)]}]
    members = [(genuine, 0, 0), (impostor, 0, 1)]
    _store_add(store, "A", members, battery, cfg, foto_id="uncertain:test")

    assert store.count("A") == 2          # 1 previo + solo el genuino
    encs = store.person_encodings("A")
    assert float(np.max(encs @ impostor)) < 0.5


# ---------------------------------------------------------------------------
# F03 — contrato de fusión y ausencia total de señal
# ---------------------------------------------------------------------------

def test_fusion_contrato_una_sola_senal_usa_solo_esa_senal():
    s, c = fuse({"cara": LayerScore(score=0.61, confidence=0.7)},
                {"cara": 0.60, "torso": 0.15, "llm": 0.25})
    assert s == pytest.approx(0.61)
    assert c == pytest.approx(0.7)


def test_fusion_senales_ausentes_no_distorsionan():
    only = {"cara": LayerScore(score=0.55, confidence=0.9)}
    with_absent = {
        "cara": LayerScore(score=0.55, confidence=0.9),
        "torso": LayerScore(score=0.0, confidence=0.0, available=False),
        "llm": LayerScore(score=0.99, confidence=0.0),
    }
    weights = {"cara": 0.60, "torso": 0.15, "llm": 0.25}
    assert fuse(only, weights)[0] == pytest.approx(fuse(with_absent, weights)[0])


def test_fusion_sin_senales_no_divide_por_cero():
    s, c = fuse(
        {"cara": LayerScore(available=False),
         "torso": LayerScore(score=0.0, confidence=0.0)},
        {"cara": 0.60, "torso": 0.15, "llm": 0.25},
    )
    assert (s, c) == (0.0, 0.0)


def test_fusion_usa_priors_del_contrato():
    assert _weights(Config())["cara"] == pytest.approx(0.60)
    assert _weights(Config())["torso"] == pytest.approx(0.15)
    assert _weights(Config())["vlm"] == pytest.approx(0.25)
    assert _weights(Config())["openai"] == pytest.approx(0.25)
