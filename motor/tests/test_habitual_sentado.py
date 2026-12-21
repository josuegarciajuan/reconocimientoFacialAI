"""Ocupante habitual de cámara + evidencia del pipeline clásico (2026-12-21).

Incidente: una persona sentada en su puesto (ojos cámara 4) quedó con 619
estancias en 6 h y ~50 personas "confirmadas" con 1-2 fotos cada una (la misma
persona). Causa: sus crops en perfil/cabeza girada quedaban en
uncertain/review y con RF_AUTOENROLL_NEW=1 cada duda creaba una persona nueva.

Cubre:
  - habitual_choice: tabla de verdad (persona reciente, umbral, margen global).
  - CameraMemory: recuerda por cámara dentro de la ventana; caduca fuera.
  - Config: defaults y overrides RF_HABITUAL_*.
  - _habitual_override del clasificador: end-to-end con memoria preparada.
  - _evidence_record: escribe el ledger que lee la consolidación
    (`consolidar_nacidos._moving_evidence_side`).
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.habitual import CameraMemory, habitual_choice, memory_path
from motor.core.config import Config


# ---------------------------------------------------------------------------
# habitual_choice (función pura)
# ---------------------------------------------------------------------------

def test_habitual_choice_asigna_persona_reciente():
    sel = habitual_choice(["P10"], {"P10": 0.46, "P99": 0.30}, 0.46)
    assert sel == ("P10", 0.46)


def test_habitual_choice_ignora_persona_no_reciente():
    assert habitual_choice(["P10"], {"P10": 0.60, "P77": 0.50}, 0.60) == ("P10", 0.60)
    assert habitual_choice(["P10"], {"P77": 0.90}, 0.90) is None


def test_habitual_choice_respeta_umbral_min_cos():
    assert habitual_choice(["P10"], {"P10": 0.39}, 0.39, min_cos=0.40) is None
    assert habitual_choice(["P10"], {"P10": 0.40}, 0.40, min_cos=0.40) == ("P10", 0.40)


def test_habitual_choice_no_pisa_mejor_candidato_global():
    # El mejor candidato global es otro (no reciente) y saca ventaja clara.
    assert habitual_choice(["P10"], {"P10": 0.50, "P55": 0.70}, 0.70) is None
    # Diferencia dentro de la tolerancia: se acepta la habitual.
    assert habitual_choice(["P10"], {"P10": 0.50, "P55": 0.51}, 0.51,
                           tolerance=0.02) == ("P10", 0.50)


def test_habitual_choice_vacio_o_none():
    assert habitual_choice([], {"P10": 0.9}, 0.9) is None
    assert habitual_choice(["P10"], {}, 0.0) is None
    assert habitual_choice(None, None, 0.0) is None


def test_habitual_choice_varias_recientes_gana_la_mejor():
    sel = habitual_choice(["P10", "P11"], {"P10": 0.42, "P11": 0.55}, 0.55)
    assert sel == ("P11", 0.55)


# ---------------------------------------------------------------------------
# CameraMemory
# ---------------------------------------------------------------------------

def test_camera_memory_recuerda_dentro_de_la_ventana(tmp_path):
    mem = CameraMemory(str(tmp_path), "1", window_s=120)
    t0 = 1_800_000_000.0
    mem.remember("4", "P10", ts=t0)
    assert mem.recent("4", now=t0 + 30) == ["P10"]
    assert mem.recent("4", now=t0 + 121) == []
    assert mem.recent("2", now=t0 + 1) == []
    assert memory_path(str(tmp_path), "1").endswith("motor/camera_memory/1.json")


def test_camera_memory_ultima_asignacion_manda(tmp_path):
    mem = CameraMemory(str(tmp_path), "1", window_s=120)
    t0 = 1_800_000_000.0
    mem.remember("4", "P10", ts=t0)
    mem.remember("4", "P11", ts=t0 + 10)
    assert mem.recent("4", now=t0 + 20)[0] == "P11"
    # Un ts más viejo no retrocede la última vez vista.
    mem.remember("4", "P11", ts=t0 + 5)
    assert mem.recent("4", now=t0 + 130) == ["P11"]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def test_config_defaults_habitual():
    cfg = Config()
    assert cfg.habitual_enabled is True
    assert cfg.habitual_window_s == 120.0
    assert cfg.habitual_min_cos == 0.40
    assert cfg.habitual_tolerance == 0.02


def test_config_env_habitual(tmp_path):
    (tmp_path / ".env").write_text(
        "RF_HABITUAL_ENABLED=0\nRF_HABITUAL_WINDOW_S=60\n"
        "RF_HABITUAL_MIN_COS=0.45\nRF_HABITUAL_TOLERANCE=0.05\n",
        encoding="utf-8")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.habitual_enabled is False
    assert cfg.habitual_window_s == 60.0
    assert cfg.habitual_min_cos == 0.45
    assert cfg.habitual_tolerance == 0.05


# ---------------------------------------------------------------------------
# Integración en el clasificador
# ---------------------------------------------------------------------------

def test_habitual_override_lee_memoria_de_camara(tmp_path):
    from motor.clasificador import _habitual_override
    t0 = time.time()
    CameraMemory(str(tmp_path), "1", window_s=120).remember("4", "P10", ts=t0)
    cfg = Config()
    result = SimpleNamespace(best_score=0.43)
    sel = _habitual_override(str(tmp_path), "1", "4",
                             {"P10": 0.44, "P99": 0.20}, result, cfg, t0)
    assert sel == ("P10", 0.44)
    # Desactivado por config: no actúa.
    cfg.habitual_enabled = False
    assert _habitual_override(str(tmp_path), "1", "4",
                              {"P10": 0.44, "P99": 0.20}, result, cfg, t0) is None


def test_camera_memory_remember_y_override(tmp_path):
    from motor.clasificador import _camera_memory_remember, _habitual_override
    cfg = Config()
    t0 = time.time()
    _camera_memory_remember(str(tmp_path), "1", "4", "P10", t0, cfg)
    result = SimpleNamespace(best_score=0.42)
    assert _habitual_override(str(tmp_path), "1", "4",
                              {"P10": 0.43}, result, cfg, t0 + 5) == ("P10", 0.43)


def test_evidence_record_alimenta_la_consolidacion(tmp_path):
    from motor.clasificador import _evidence_record, _evidence_flush
    import motor.consolidar_nacidos as cn
    rep_face = SimpleNamespace(bbox=(10.0, 20.0, 70.0, 100.0))  # lado 80 px
    emb = np.asarray([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    _evidence_record(str(tmp_path), "1", "4", "P10", "birth", rep_face, [emb],
                     ts=time.time(), score=0.9, second=0.2, pose="frontal",
                     cfg=Config(), event_id="frame_1")
    _evidence_flush()
    cn._EVIDENCE_CACHE.clear()
    side = cn._moving_evidence_side(str(tmp_path), "1", "P10")
    assert side == pytest.approx(80.0)
    rows = cn._evidence_rows(str(tmp_path), "1", "P10")
    assert rows and rows[0]["pose"] == "frontal"


def test_consolidacion_no_retiene_si_el_origen_no_tiene_fila(tmp_path):
    """Con ledger activo, una identidad antigua sin filas propias no debe
    bloquear la fusión si el par tiene tamaño suficiente en otra fila."""
    import motor.consolidar_nacidos as cn
    from motor.core.config import Config as _Cfg
    cfg = _Cfg()
    cfg.consolidate_min_face_side = 40.0
    cfg.merge_side_moving = True
    # Ledger con SOLO evidencia de la persona destino `B`.
    path = tmp_path / "motor" / "identity_evidence" / "1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        import json
        fh.write(json.dumps({"schema": 1, "local_id": 1, "persons": {
            "B": [{"ts": time.time(), "side": 80.0, "camera_id": "4",
                   "pose": "frontal", "emb": ""}],
        }}))
    cn._EVIDENCE_CACHE.clear()
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "A", "B", cfg) is True
    # Sin ningún tamaño conocido en el par: se retiene (no se asume calidad).
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "X", "Y", cfg) is False
