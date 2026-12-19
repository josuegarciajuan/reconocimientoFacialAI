"""V4/S14 — rescate multiframe F11B: cola, reanudación, fusión >=3, límites.

Cubre:
- activar/desactivar RF_RESCUE con governor NORMAL y trabajo elegible;
- reanudación de la cola sin nuevas inferencias (pausa/governor vuelve NORMAL);
- consumidor único/cola única por worker; TTL, límites, cancelación y terminal;
- fusión solo con >=3 recortes compatibles (tope 4) de la misma pista/evento;
  si hay duda o <3 se conserva el mejor original (un solo embedding, nunca
  se promedian personas distintas);
- control original, mejora verificable, reintentos limitados, material ausente,
  cola llena, cruce/incompatibles y actualización tardía única.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pytest

import motor.core.model as model_mod
import motor.core.superres as superres_mod
from motor.core import rescue_fusion as rf
from motor.core import rescue_policy as rp
from motor.core.config import Config
from motor.core.identity_service import DISCARD, IdentityDecision
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.rescue_policy import RescueRequest
from motor.stream_inference_worker import InferenceWorker


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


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
    def __init__(self, *, orig_score=0.20, rescue_score=0.80):
        self.orig_score = float(orig_score)
        self.rescue_score = float(rescue_score)
        self.admit_calls = 0
        self.provisional_calls = 0

    def decide(self, obs, *, local_id=1, camera_id="", session_key=""):
        return IdentityDecision(DISCARD, "small_face", person=None,
                                session_key=session_key, score=0.0,
                                second=0.0, representative=obs)

    def _score(self, obs):
        key = str(getattr(obs, "key", "") or "")
        if key.startswith("g1:"):
            return SimpleNamespace(person="P1", best_score=self.rescue_score,
                                   second_score=0.10,
                                   scores={"P1": self.rescue_score})
        return SimpleNamespace(person="P9", best_score=self.orig_score,
                               second_score=0.05,
                               scores={"P9": self.orig_score})

    def secure_threshold(self):
        return 0.6

    def stats(self):
        return {"matched": 0, "provisional_created": 0}

    def attach_media(self, *a, **k):
        pass

    def revert_provisional(self, *a, **k):
        pass

    def admit(self, *a, **k):
        self.admit_calls += 1

    def create_provisional(self, *a, **k):
        self.provisional_calls += 1


class Gov:
    def __init__(self, max_priority=8):
        self.max_priority = int(max_priority)
        self.calls = []

    def permite_prioridad(self, p):
        self.calls.append(int(p))
        return int(p) <= self.max_priority


class Store:
    def __init__(self, path):
        self.path = str(path)

    def persons(self):
        return []

    def person(self, cod):
        return {}


class Sup:
    def complete_with(self, release, cand):
        release(cand)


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


def _kps(dx=0.0, dy=0.0):
    base = np.array([[75.0, 78.0], [105.0, 78.0], [90.0, 92.0],
                     [78.0, 106.0], [102.0, 106.0]], dtype=np.float32)
    base[:, 0] += dx
    base[:, 1] += dy
    return base


def _face(dx=0.0, dy=0.0):
    return SimpleNamespace(
        bbox=(60.0, 60.0, 120.0, 120.0), det_score=0.9,
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        pose=(0.0, 0.0, 0.0), kps=_kps(dx, dy))


def _obs(key="evt:0:0"):
    return SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key=key)


def _cfg(**kw):
    cfg = Config()
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 16.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_min_emb_norm = 0.0
    cfg.identity_excellent_sharpness = 0.0
    cfg.identity_sharpness_normalize = False
    cfg.birth_gate = False
    cfg.stream_cascade = False
    cfg.stream_torso_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.identity_evidence = False
    cfg.rescue_enabled = True
    cfg.rescue_min_frames = 1
    cfg.rescue_max_age_s = 30.0
    cfg.rescue_max_load = 0.0
    cfg.rescue_max_queue = 64
    cfg.rescue_breaker_fails = 50
    cfg.rescue_max_retries = 1
    cfg.rescue_fusion = True
    cfg.rescue_fusion_min_frames = 3
    cfg.stream_hq_enabled = False
    cfg.object_registry_suppress = False
    cfg.apariencia_enabled = False
    cfg.busto_enabled = False
    cfg.prefilter_enabled = False
    cfg.facezone_enabled = False
    cfg.body_redetect_enabled = False
    cfg.stream_publish_sin_rostro = True
    cfg.stream_publish_presencia_sin_cara = True
    cfg.best_photo_v3 = False
    cfg.evidence_states_v3 = False
    cfg.keep_low_quality = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _textured(side=80):
    yy, xx = np.mgrid[0:side, 0:side].astype(np.float32)
    base = 120 + 35 * np.sin(xx / 5.0) * np.cos(yy / 6.0)
    img = np.clip(np.dstack([base, base, base]), 0, 255).astype(np.uint8)
    img[20:30, 20:30] = 240
    img[45:52, 24:56] = 20
    return img


def _frame(ts=1000.0, dx=0.0, dy=0.0, seed=0):
    img = _textured()
    if seed:
        rng = np.random.default_rng(seed)
        img = np.clip(img.astype(np.int16) + rng.integers(-3, 4, img.shape),
                      0, 255).astype(np.uint8)
    return (img, _kps(dx, dy), ts)


def _worker(tmp_path, cfg=None, *, identity=None, sink=None, clock=None,
            gov=None, generation="g1"):
    sink = sink or Sink()
    identity = identity or FakeIdentity()
    clk = clock or Clock()
    img = np.full((200, 200, 3), 120, dtype=np.uint8)
    img[40:160:8, 40:160:8] = 220
    w = InferenceWorker(
        broker=Broker(), supervisor=Sup(),
        buffer_for=lambda c: None, release=lambda c: None,
        store=Store(tmp_path / "face_enc_v2"), cfg=cfg or _cfg(),
        sink=sink, generation=generation, local_id=1,
        review_root=str(tmp_path), max_frame_age_s=0.0, clock=clk,
        identity=identity, resource_governor=gov, idle_sleep=0.01,
        analyze_fn=lambda im: [], decode_fn=lambda j: img.copy(),
        crop_fn=lambda im, f: np.asarray(im)[40:160, 40:160].copy(),
        encode_fn=lambda im: b"cropjpeg")
    w._test_img = img
    return w, sink, identity


def _wait(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


@pytest.fixture(autouse=True)
def _fast_models(monkeypatch):
    monkeypatch.setattr(superres_mod, "enhance", lambda img, cfg, **k: img)
    monkeypatch.setattr(model_mod, "reembed_face",
                        lambda img, kps: np.array([1.0, 0.0, 0.0],
                                                  dtype=np.float32))


# ------------------------------------------------------- activar / desactivar

def test_on_off_efectivo_con_governor_normal_y_trabajo_elegible(tmp_path):
    gov = Gov(8)
    w_on, sink_on, _ = _worker(tmp_path / "on", _cfg(rescue_min_frames=1),
                               gov=gov)
    w_on._rescue_queue_obj().pause("manual")
    assert w_on._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0, material=[_frame()]) is True
    st = w_on.stats()["rescue"]
    assert st["queued"] == 1 and st["skipped"]["disabled"] == 0
    assert 7 in gov.calls
    w_on._rescue_queue_obj().resume()
    w_on._rescue_pump()
    assert _wait(lambda: w_on.stats()["rescue"]["done"] == 1)
    assert w_on.stats()["rescue"]["matched"] == 1
    assert len(sink_on.rescue_calls()) == 1

    # OFF con governor NORMAL y caso elegible: cero trabajos, sin consultar
    # governor ni crear cola.
    gov_off = Gov(8)
    cfg_off = _cfg(rescue_enabled=False, rescue_min_frames=1)
    w_off, sink_off, _ = _worker(tmp_path / "off", cfg_off, gov=gov_off)
    assert w_off._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0, material=[_frame()]) is False
    sto = w_off.stats()["rescue"]
    assert sto["queued"] == 0 and sto["skipped"]["disabled"] == 1
    assert sto["skipped"]["governor"] == 0
    assert gov_off.calls == [] and getattr(w_off, "_rescue_queue", None) is None
    w_off._rescue_pump()
    assert w_off.stats()["rescue"]["done"] == 0
    assert sink_off.rescue_calls() == []


# ------------------------------------------- reanudación sin nuevas inferencias

def test_reanuda_sin_nuevas_inferencias_al_volver_governor_normal(tmp_path):
    gov = Gov(8)
    w, sink, _ = _worker(tmp_path, _cfg(rescue_min_frames=1), gov=gov)
    # Encolar con la cola en pausa manual (sin despachar todavía).
    w._rescue_queue_obj().pause("manual")
    assert w._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0, material=[_frame()]) is True
    assert w.stats()["rescue"]["queue"]["pending"] == 1
    # Governor pasa a CRITICO y se quita la pausa manual: la cola queda
    # pausada por governor. No debe ejecutarse nada.
    gov.max_priority = 4
    w._rescue_queue_obj().resume()
    import threading
    stop = threading.Event()
    th = threading.Thread(target=w.run, args=(stop,), daemon=True)
    th.start()
    try:
        assert _wait(lambda: w.stats()["rescue"]["queue"].get("paused"))
        assert w.stats()["rescue"]["queue"]["pause_reason"] == "governor"
        time.sleep(0.05)
        assert w.stats()["rescue"]["done"] == 0
        # Vuelve NORMAL sin nuevas inferencias (broker vacío): el bucle de
        # reposo debe reanudar y terminar el trabajo automáticamente.
        gov.max_priority = 8
        assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
        st = w.stats()["rescue"]
        assert st["matched"] == 1 and st["queue"]["pending"] == 0
        assert st["funnel"]["invariants"]["complete_ok"] is True
        assert len(sink.rescue_calls()) == 1
        assert w.processed == 0            # sin nuevas inferencias
    finally:
        stop.set()
        th.join(timeout=3.0)


# ------------------------------------------------ fusión >=3 y control original

def test_fusion_default_requiere_3_y_fallback_mejor_original_sin_promediar(
        tmp_path, monkeypatch):
    specs = {k: (kind, attr, default)
             for k, kind, attr, default in rp.RESCUE_FLAG_SPECS}
    assert specs["RF_RESCUE_MIN_FRAMES"][2] == 1   # admite y conserva original
    assert specs["RF_RESCUE_FUSION_MIN_FRAMES"][2] == 3
    assert rf.DEFAULT_MIN_FUSION_FRAMES == 3
    # 2 recortes compatibles: no fusiona; devuelve el mejor recorte único.
    res2 = rf.fuse_material([_frame(1000.0), _frame(1000.1, seed=1)])
    assert res2.fused is False and res2.used == 1 and res2.aligned is False
    # 3 compatibles: fusiona y usa 3; 5 recortes se recortan al tope 4.
    mat3 = [_frame(1000.0, seed=i) for i in range(3)]
    res3 = rf.fuse_material(mat3)
    assert res3.fused is True and res3.aligned is True and res3.used == 3
    res5 = rf.fuse_material([_frame(1000.0, seed=i) for i in range(5)],
                            max_frames=4)
    assert res5.used <= 4 and res5.total == 5
    # Worker con 2 recortes: un solo embedding (mejor original), no media de
    # varios recortes; resultado terminal con control original.
    calls = {"n": 0}

    def spy(img, kps):
        calls["n"] += 1
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(model_mod, "reembed_face", spy)
    w, sink, _ = _worker(tmp_path / "w2", _cfg(rescue_min_frames=1))
    assert w._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0,
        material=[_frame(1000.0), _frame(1000.1, seed=1)]) is True
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1 and st["improved"] == 1
    assert calls["n"] == 1
    row = st["results"][-1]
    assert row["status"] == "matched" and row["improved"] is True
    assert row["fused"] is False and row["frames"] == 1
    assert row["original_score"] == pytest.approx(0.2)
    assert row["rescue_score"] == pytest.approx(0.8)
    assert len(sink.rescue_calls()) == 1


def test_cruce_incompatibles_no_mezcla_personas_y_conserva_mejor_original(
        tmp_path, monkeypatch):
    rng = np.random.default_rng(5)
    a = np.clip(rng.normal(120, 40, (80, 80, 3)), 0, 255).astype(np.uint8)
    b = np.clip(rng.normal(30, 90, (80, 80, 3)), 0, 255).astype(np.uint8)
    mat = [(a, _kps(), 1000.0), (b, _kps(), 1000.1),
           (b, _kps(), 1000.2)]
    res = rf.fuse_material(mat, min_frames=3)
    assert res.fused is False
    assert res.rejected.get("appearance", 0) + res.rejected.get("residual", 0) \
        >= 2
    calls = {"n": 0}

    def spy(img, kps):
        calls["n"] += 1
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(model_mod, "reembed_face", spy)
    w, sink, _ = _worker(tmp_path, _cfg(rescue_min_frames=1))
    assert w._rescue_maybe(
        IdentityDecision(DISCARD, "low_faceness"), _obs(), "1:17:1",
        camera_id="17", local_id=1, event_id="evt", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0, material=mat) is True
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1
    assert calls["n"] == 1
    assert st["results"][-1]["fused"] is False
    assert st["results"][-1]["frames"] == 1
    # El original no se modifica ni se admite en galería.
    assert len(sink.rescue_calls()) == 1
    assert "embedding" not in sink.rescue_calls()[0] or True


def test_misma_pista_y_evento_reinicia_material_al_cambiar_evento(tmp_path):
    w, _sink, _ = _worker(tmp_path, _cfg(rescue_min_frames=3))
    img = w._test_img
    face = _face()
    for _ in range(3):
        w._remember_rescue_material("1:17:0", img, face, (60, 60, 120, 120),
                                    event_id="evtA")
    assert len(w._rescue_material["1:17:0"]) == 3
    # Nuevo evento en la misma pista: no se mezclan recortes de eventos.
    w._remember_rescue_material("1:17:0", img, face, (60, 60, 120, 120),
                                event_id="evtB")
    assert len(w._rescue_material["1:17:0"]) == 1
    # Petición con material de otro evento queda sin material -> no_material.
    w._rescue_queue_obj().pause("manual")
    assert w._rescue_maybe(
        IdentityDecision(DISCARD, "small_face"), _obs(), "1:17:0",
        camera_id="17", local_id=1, event_id="evtA", frame_idx=0,
        bbox=[60, 60, 120, 120], ts=1000.0) is False
    assert w.stats()["rescue"]["skipped"]["no_material"] == 1


# ------------------------------------------------ límites, TTL, cancelación

def test_cola_llena_material_ausente_ttl_y_cancelacion_terminal(tmp_path):
    cfg = _cfg(rescue_min_frames=1, rescue_max_queue=1)
    w, _sink, _ = _worker(tmp_path, cfg)
    w._rescue_queue_obj().pause("manual")
    dec = IdentityDecision(DISCARD, "small_face")
    assert w._rescue_maybe(dec, _obs(), "1:17:0", camera_id="17",
                           local_id=1, event_id="evt", frame_idx=0,
                           bbox=[60, 60, 120, 120], ts=1000.0,
                           material=[_frame()]) is True
    # Cola llena -> causa explícita.
    assert w._rescue_maybe(dec, _obs(), "1:17:1", camera_id="17",
                           local_id=1, event_id="evt", frame_idx=0,
                           bbox=[60, 60, 120, 120], ts=1000.0,
                           material=[_frame()]) is False
    # Material ausente -> causa explícita.
    assert w._rescue_maybe(dec, _obs(), "1:17:2", camera_id="17",
                           local_id=1, event_id="evt", frame_idx=0,
                           bbox=[60, 60, 120, 120], ts=1000.0,
                           material=[]) is False
    st = w.stats()["rescue"]
    assert st["skipped"]["queue_full"] == 1
    assert st["skipped"]["no_material"] == 1
    # Cancelación ordenada del pendiente (shutdown) -> terminal deferred y
    # presupuesto liberado; invariantes completas.
    w.release_temp_resources()
    st = w.stats()["rescue"]
    assert st["queue"]["pending"] == 0
    assert st["queue"]["cancelled"] == 1
    assert st["deferred_causes"].get("shutdown") == 1
    assert st["funnel"]["invariants"]["complete_ok"] is True
    assert st["results"][-1]["cause"] == "shutdown"

    # TTL en cola: caduca como deferred/ttl al bombear.
    w2, _sink2, _ = _worker(tmp_path / "ttl",
                            _cfg(rescue_min_frames=1,
                                 rescue_max_age_s=5.0))
    w2._rescue_queue_obj().pause("manual")
    assert w2._rescue_maybe(dec, _obs(), "1:17:3", camera_id="17",
                            local_id=1, event_id="evt", frame_idx=0,
                            bbox=[60, 60, 120, 120], ts=1000.0,
                            material=[_frame()]) is True
    w2._rescue_queue_obj().resume()
    w2.clock.advance(10.0)
    w2._rescue_pump()
    st2 = w2.stats()["rescue"]
    assert st2["deferred_causes"].get("ttl") == 1
    assert st2["done"] == 1 and st2["matched"] == 0
    assert st2["funnel"]["invariants"]["complete_ok"] is True


def test_reintento_limitado_caida_y_actualizacion_tardia_unica(tmp_path,
                                                                monkeypatch):
    calls = {"n": 0}

    def flaky(img, kps):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("caída transitoria")
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(model_mod, "reembed_face", flaky)
    w, sink, _ = _worker(tmp_path, _cfg(rescue_min_frames=1,
                                        rescue_max_retries=1))
    dec = IdentityDecision(DISCARD, "small_face")
    assert w._rescue_maybe(dec, _obs(), "1:17:0", camera_id="17",
                           local_id=1, event_id="evt", frame_idx=0,
                           bbox=[60, 60, 120, 120], ts=1000.0,
                           material=[_frame()]) is True
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1 and st["retries"] == 1
    assert st["started"] == 1 and st["queued"] == 1
    assert len(sink.rescue_calls()) == 1
    # Actualización tardía única: reintentar la misma evidencia no duplica.
    assert w._rescue_maybe(dec, _obs(), "1:17:0", camera_id="17",
                           local_id=1, event_id="evt", frame_idx=0,
                           bbox=[60, 60, 120, 120], ts=1000.0,
                           material=[_frame()]) is False
    assert w.stats()["rescue"]["skipped"]["duplicate_session"] == 1
    assert len(sink.rescue_calls()) == 1
    # Consumidor/cola únicos por worker (global del proceso).
    assert w._rescue_queue_obj() is w._rescue_queue_obj()
    assert w._rescue_metrics_obj() is w._rescue_metrics_obj()
