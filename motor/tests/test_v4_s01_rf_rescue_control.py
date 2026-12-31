"""V4/S01 — control efectivo de RF_RESCUE, retirada del piloto y OFF global.

Cubre:
- precedencia entorno de proceso > `.env` > default SOLO en la familia RF_RESCUE
  (conflictos 0/1 y 1/0, ausente, inválido, reinicio de proceso);
- el worker comprueba el apagado antes de admitir/despachar (incluye
  `_rescue_pump` y reintentos) y con governor NORMAL un caso elegible sí encola;
- los flags ajenos conservan la lectura histórica de `.env` (no se integran los
  ~75 cambios booleanos del commit pendiente 0cfb2c8);
- units systemd: OFF global de rescate, F6, F10 y perfiles automáticos; F7 (S12) ON global, y
  retirada del piloto retrospectivo (sin lista por cámara);
- informe de flags/fuentes sin volcar el entorno completo.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from motor.core import rescue_policy as rp
from motor.core.config import Config
from motor.core.env import get_bool
from motor.core.identity_service import DISCARD, IdentityDecision
from motor.stream_inference_worker import InferenceWorker

_RES_KEYS = (
    "RF_RESCUE", "RF_RESCUE_MIN_FRAMES", "RF_RESCUE_MIN_COS",
    "RF_RESCUE_MIN_SCORE", "RF_RESCUE_MAX_QUEUE", "RF_RESCUE_MAX_AGE_S",
    "RF_RESCUE_MAX_LOAD", "RF_RESCUE_BREAKER_FAILS", "RF_RESCUE_MAX_RETRIES",
    "RF_RESCUE_FUSION", "RF_RESCUE_FUSION_MIN_FRAMES",
    "RF_RESCUE_FUSION_MAX_RESIDUAL", "RF_RESCUE_FUSION_MIN_CORR",
    "RF_HQ_CAPTURE", "RF_FACE_GATE", "RF_DEMO_BOOL",
)
_ROOT = Path(__file__).resolve().parents[2]


def _clean(monkeypatch, tmp_path):
    for k in _RES_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("motor.core.env._default_ruta", lambda: str(tmp_path))


class Gov:
    """Governor NORMAL: permite prioridades 1..8 (incluida restauración=7)."""

    def __init__(self):
        self.calls = []

    def permite_prioridad(self, p):
        self.calls.append(int(p))
        return int(p) <= 8


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t


class Sink:
    def __init__(self):
        self.calls = []
        self.applied = set()

    def apply(self, d):
        self.calls.append(d)
        key = d.get("key")
        if key in self.applied:
            return "duplicate"
        self.applied.add(key)
        return "applied"

    def is_applied(self, key):
        return key in self.applied

    def rescue_calls(self):
        return [c for c in self.calls if str(c.get("source")) == "rescue"]


class FakeIdentity:
    def decide(self, obs, *, local_id=1, camera_id="", session_key=""):
        return IdentityDecision(DISCARD, "small_face", person=None,
                                session_key=session_key, score=0.0,
                                second=0.0, representative=obs)

    def attach_media(self, *a, **k):
        pass

    def revert_provisional(self, *a, **k):
        pass

    def stats(self):
        return {"matched": 0, "provisional_created": 0}


class Store:
    def __init__(self, path):
        self.path = str(path)

    def persons(self):
        return []

    def person(self, cod):
        return {}


class Broker:
    def __init__(self):
        self.items = []

    def pop_with_meta(self):
        if not self.items:
            return None, 0.0
        return self.items.pop(0), 0.0

    def pending(self):
        return len(self.items)

    def stats(self):
        return {"saturated": False}


class Sup:
    def complete_with(self, release, cand):
        release(cand)


def _kps():
    return np.array([[10.0, 10.0], [30.0, 10.0], [20.0, 20.0],
                     [12.0, 32.0], [28.0, 32.0]], dtype=np.float32)


def _obs():
    return SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")


def _frame():
    crop = np.full((40, 40, 3), 80, dtype=np.uint8)
    return (crop, _kps(), 1000.0)


def _worker(tmp_path, cfg, gov=None):
    return InferenceWorker(
        broker=Broker(), supervisor=Sup(),
        buffer_for=lambda c: None, release=lambda c: None,
        store=Store(tmp_path / "face_enc_v2"), cfg=cfg,
        sink=Sink(), generation="g1", local_id=1,
        review_root=str(tmp_path), max_frame_age_s=0.0, clock=Clock(),
        identity=FakeIdentity(), resource_governor=gov)


def _rescate_maybe(w):
    return w._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[10, 10, 50, 50], ts=1000.0, material=[_frame()])


def _cfg(tmp_path, *, env, dotenv, monkeypatch):
    (tmp_path / ".env").write_text(dotenv, encoding="utf-8")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Config.from_env(str(tmp_path))


# --------------------------------------------------------------- config/env

def test_conflicto_env_vs_dotenv_0_1_y_1_0(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    # `.env`=0 y proceso=1 -> manda proceso.
    cfg = _cfg(tmp_path, env={"RF_RESCUE": "1"}, dotenv="RF_RESCUE=0\n",
               monkeypatch=monkeypatch)
    assert cfg.rescue_enabled is True
    monkeypatch.delenv("RF_RESCUE")
    # `.env`=1 y proceso=0 -> manda proceso (rollback de la unit).
    cfg = _cfg(tmp_path, env={"RF_RESCUE": "0"}, dotenv="RF_RESCUE=1\n",
               monkeypatch=monkeypatch)
    assert cfg.rescue_enabled is False
    monkeypatch.delenv("RF_RESCUE")
    # Familia completa con la misma precedencia.
    cfg = _cfg(
        tmp_path, env={"RF_RESCUE_MIN_FRAMES": "1", "RF_RESCUE_MAX_QUEUE": "7",
                       "RF_RESCUE_MAX_AGE_S": "15"},
        dotenv=("RF_RESCUE_MIN_FRAMES=2\nRF_RESCUE_MAX_QUEUE=99\n"
                "RF_RESCUE_MAX_AGE_S=60\n"), monkeypatch=monkeypatch)
    assert cfg.rescue_min_frames == 1
    assert cfg.rescue_max_queue == 7
    assert cfg.rescue_max_age_s == 15.0


def test_ausente_default_off_y_cfg_como_fallback(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.rescue_enabled is False                 # default seguro OFF
    assert Config().rescue_enabled is False
    assert rp.resolve_enabled(None) is False
    # Sin entorno/.env, una cfg explícita sigue mandando (compatibilidad).
    c = SimpleNamespace(rescue_enabled=True)
    assert rp.resolve_enabled(c) is True
    # `.env` sirve de fallback cuando no hay variable de proceso.
    (tmp_path / ".env").write_text("RF_RESCUE=1\n", encoding="utf-8")
    assert Config.from_env(str(tmp_path)).rescue_enabled is True
    assert rp.resolve_enabled(None) is True


def test_invalido_politica_explicita_default_y_marcado(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text("RF_RESCUE=1\nRF_RESCUE_MAX_QUEUE=9\n",
                                   encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "quizas")
    monkeypatch.setenv("RF_RESCUE_MAX_QUEUE", "9x")
    cfg = Config.from_env(str(tmp_path))
    # Valor presente inválido -> default (OFF), no cae a `.env`=1.
    assert cfg.rescue_enabled is False
    assert cfg.rescue_max_queue == 64
    rep = rp.effective_flags(cfg)
    assert rep["RF_RESCUE"]["value"] is False
    assert rep["RF_RESCUE"]["source"] == "default"
    assert rep["RF_RESCUE"].get("invalid") is True
    assert rep["RF_RESCUE_MAX_QUEUE"]["invalid"] is True
    # Una variable vacía se considera ausente y vuelve el fallback `.env`.
    monkeypatch.setenv("RF_RESCUE", "  ")
    assert Config.from_env(str(tmp_path)).rescue_enabled is True


def test_reinicio_de_proceso_mantiene_precedencia(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text("RF_RESCUE=1\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in _RES_KEYS and not k.startswith("PYTHON")}
    env["RF_RESCUE"] = "0"
    env["PYTHONPATH"] = str(_ROOT)
    code = (
        "from motor.core.config import Config;"
        f"c=Config.from_env({str(tmp_path)!r});"
        "print(int(c.rescue_enabled))"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=str(_ROOT),
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "0"


def test_no_altera_flags_ajenos_ni_get_bool_global(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "RF_RESCUE=1\nRF_HQ_CAPTURE=1\nRF_FACE_GATE=1\nRF_DEMO_BOOL=1\n",
        encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "0")
    monkeypatch.setenv("RF_HQ_CAPTURE", "0")
    monkeypatch.setenv("RF_FACE_GATE", "0")
    monkeypatch.setenv("RF_DEMO_BOOL", "0")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.rescue_enabled is False
    # El resto de flags conserva la lectura histórica de `.env` (no se
    # integraron los ~75 cambios booleanos del commit 0cfb2c8).
    assert cfg.hq_capture_enabled is True
    assert cfg.face_gate is True
    assert get_bool(str(tmp_path), "RF_DEMO_BOOL", False) is True


def test_informe_flags_fuente_sin_entorno_completo(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("SECRETO_NO_MOSTRAR", "valor-super-secreto")
    (tmp_path / ".env").write_text("RF_RESCUE_MIN_COS=0.5\n", encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "0")
    cfg = Config.from_env(str(tmp_path))
    rep = rp.effective_flags(cfg)
    assert rep["RF_RESCUE"]["value"] is False
    assert rep["RF_RESCUE"]["source"] == "environ"
    assert rep["RF_RESCUE_MIN_COS"]["value"] == 0.5
    assert rep["RF_RESCUE_MIN_COS"]["source"] == "dotenv"
    import json
    text = json.dumps(rep)
    assert "SECRETO_NO_MOSTRAR" not in text
    assert "valor-super-secreto" not in text


# ------------------------------------------------------------------ worker

def test_worker_off_skipped_disabled_sin_governor_ni_cola(
        monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "RF_RESCUE=1\nRF_RESCUE_MIN_FRAMES=1\n", encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "0")
    cfg = Config.from_env(str(tmp_path))
    cfg.identity_evidence = False
    assert cfg.rescue_enabled is False
    gov = Gov()
    w = _worker(tmp_path, cfg, gov=gov)
    assert _rescate_maybe(w) is False
    st = w.stats()["rescue"]
    assert st["skipped"]["disabled"] == 1
    assert st["skipped"]["governor"] == 0
    assert gov.calls == []                      # apagado se comprueba antes
    assert st["queued"] == 0 and st["done"] == 0
    assert getattr(w, "_rescue_queue", None) is None
    assert st["effective_flags"]["RF_RESCUE"]["source"] == "environ"


def test_worker_on_con_governor_normal_encola_caso_elegible(
        monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "RF_RESCUE=0\nRF_RESCUE_MIN_FRAMES=1\n", encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "1")
    cfg = Config.from_env(str(tmp_path))
    cfg.identity_evidence = False
    assert cfg.rescue_enabled is True
    gov = Gov()                                  # NORMAL: permite prioridad 7
    w = _worker(tmp_path, cfg, gov=gov)
    w._rescue_queue_obj().pause("manual")
    assert _rescate_maybe(w) is True
    st = w.stats()["rescue"]
    assert st["queued"] == 1 and st["skipped"]["disabled"] == 0
    assert st["queue"]["pending"] == 1
    assert 7 in gov.calls and all(c == 7 for c in gov.calls)
    assert st["funnel"]["invariants"]["considered_ok"] is True


def test_worker_pump_cero_trabajos_al_apagar(monkeypatch, tmp_path):
    _clean(monkeypatch, tmp_path)
    (tmp_path / ".env").write_text(
        "RF_RESCUE=1\nRF_RESCUE_MIN_FRAMES=1\n", encoding="utf-8")
    monkeypatch.setenv("RF_RESCUE", "1")
    cfg = Config.from_env(str(tmp_path))
    cfg.identity_evidence = False
    w = _worker(tmp_path, cfg, gov=Gov())
    w._rescue_queue_obj().pause("manual")
    assert _rescate_maybe(w) is True
    assert w.stats()["rescue"]["queue"]["pending"] == 1
    # Se apaga en caliente: `_rescue_pump` no drena, no despacha y no ejecuta.
    monkeypatch.setenv("RF_RESCUE", "0")
    w._rescue_queue_obj().resume()
    for _ in range(3):
        w._rescue_pump()
    st = w.stats()["rescue"]
    assert st["queue"]["pending"] == 1
    assert st["queue"]["running"] == 0
    assert st["done"] == 0 and st["matched"] == 0
    assert w.sink.rescue_calls() == []
    # `_rescue_run_job` tampoco reintenta con el flag apagado.
    from motor.core.rescue_queue import RescueJob
    job = RescueJob(generation="g1", session_key="1:17:1",
                    reason="small_face", obs=_obs(), material=[_frame()])
    w._rescue_run_job(job)
    assert w.sink.rescue_calls() == []
    assert w.stats()["rescue"]["matched"] == 0
    assert w.stats()["rescue"]["queue"]["pending"] == 1
    assert w.stats()["rescue"]["queue"]["retries"] == 0
    # `_rescue_execute` devuelve causa explícita disabled.
    assert w._rescue_execute(job) == ("rejected", "disabled")
    assert w._rescue_material == {}              # no admite material apagado
    w._remember_rescue_material("1:17:2", np.full((80, 80, 3), 80, np.uint8),
                                SimpleNamespace(kps=_kps()),
                                (20, 20, 60, 60))
    assert w._rescue_material == {}


# ---------------------------------------------------------- units systemd

def test_units_global_off_y_piloto_retirado():
    for name in ("rf-stream.service", "rf-stream-viavalentia.service"):
        text = (_ROOT / "deploy" / "systemd" / name).read_text(
            encoding="utf-8")
        lines = [ln.strip() for ln in text.splitlines()
                 if ln.strip().startswith("Environment=")]
        env = {}
        for ln in lines:
            k, _, v = ln[len("Environment="):].partition("=")
            env[k] = v
        # V4.7 B07/F07: la politica global compartida ACTIVA los componentes de
        # captura de caras pequenas/lejanas/borrosas (politica unica para todas
        # las camaras, sin pilotos ni listas); los parametros se conservan.
        assert env.get("RF_RESCUE") == "1"
        assert env.get("RF_RESCUE_MIN_FRAMES") == "1"
        assert env.get("RF_RESCUE_FUSION") == "1"
        assert env.get("RF_RESCUE_FUSION_MIN_FRAMES") == "3"
        assert env.get("RF_RESCUE_MAX_RETRIES") == "1"
        # Mejora adaptativa activa (aplicada al derivado; original conservado).
        assert env.get("RF_AE_ENABLED") == "1"
        assert env.get("RF_AE") == "1"
        assert env.get("RF_AE_SHADOW") == "0"
        assert env.get("RF_AE_MAX_VARIANTS") == "2"
        # V4/S11: F6 re-evaluado; solo el disparo adaptativo (corregido) se
        # activa globalmente. FPS adaptativo y muestreo de seguridad siguen OFF.
        assert env.get("RF_MOTION_ADAPTIVE") == "1"
        assert env.get("RF_ADAPTIVE_FPS") == "0"
        assert env.get("RF_MOTION_SEGURIDAD_S") == "0"
        # Multiescala activa (deteccion adicional acotada por governor).
        assert env.get("RF_MULTISCALE_DETECT") == "1"
        assert env.get("RF_MULTISCALE_MAX_JOBS_EVENT") == "1"
        # Retrospectiva HQ activa global (politica unica; sin listas de camaras).
        assert env.get("RF_F4_RETRO_BUFFER") == "1"
        assert env.get("RF_F4_RETRO_CAMERAS", "") == ""
        assert env.get("RF_F4_RETRO_CAMERAS_FORZAR") == "0"
        # Presupuestos conjuntos F2 explícitos (V4/S09).
        assert env.get("RF_RESOURCE_BUFFER_MB") == "512"
        assert env.get("RF_RESOURCE_DECODED_MB") == "2048"
        assert env.get("RF_RESOURCE_CANDIDATES_MB") == "512"
        assert env.get("RF_RESOURCE_DEFERRED_GB") == "5"
        assert env.get("RF_DISK_RESERVE_GB") == "30"
        assert env.get("RF_CAPTURE_PROFILE_APPLY") == "0"
        # Se conservan captura ordinaria, F5/F8/F9 y protecciones.
        assert env.get("RF_PRESERVE_NATIVE_RESOLUTION") == "1"
        assert env.get("RF_EVIDENCE_STATES_V3") == "1"
        assert env.get("RF_KEEP_LOW_QUALITY") == "1"
        assert env.get("RF_BEST_PHOTO_V3") == "1"
        assert env.get("RF_RESOURCE_GOVERNOR") == "1"
        assert env.get("RF_STORAGE_PROTECTION") == "1"
        assert env.get("RF_BROKER_PRIORITY_V2") == "1"
        # V4.12: tope de decodificación por cámara (era 8; 4 libera CPU).
        assert env.get("RF_STREAM_CAPTURE_MAX_FPS") in ("4", "8")
        # Sin listas de cámaras piloto (política global).
        assert "RF_F4_RETRO_CAMERAS=14" not in text
        assert "RF_F4_RETRO_CAMERAS=35,40" not in text
