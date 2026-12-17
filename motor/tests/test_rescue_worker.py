"""Tests V3/F11B — integración del rescate multiframe en el worker.

Cubre las correcciones C1–C7 del contrato F11A y los tests 11.5/§7:
- se encola aunque la pista ya publicó sin_rostro (C1),
- un solo recorte no se rechaza en silencio (C2) y min_frames configurable,
- material independiente de HQ (C5),
- motivos defer de calidad (C3),
- carga relativa (C4),
- late=True no stale y no retrocede _last_publish_ts (C6),
- alineación/fusión y embudo exacto (C7/I3),
- misma clave sidecar, sin admisión/creación de persona (I1/I4),
- pausa/reanudación por governor, reintentos limitados y no duplicar.
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pytest

import motor.core.model as model_mod
import motor.core.superres as superres_mod
from motor.core.config import Config
from motor.core.identity_service import DISCARD, MATCH, IdentityDecision
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.rescue_policy import RescueRequest
from motor.stream_inference_worker import InferenceWorker, build_sidecar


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
        self.apply_count = {}

    def apply(self, d):
        self.calls.append(d)
        key = d.get("key")
        if key in self.applied:
            return "duplicate"
        self.applied.add(key)
        self.apply_count[key] = self.apply_count.get(key, 0) + 1
        return "applied"

    def is_applied(self, key):
        return key in self.applied

    def rescue_calls(self):
        return [c for c in self.calls if str(c.get("source")) == "rescue"]


class FakeIdentity:
    def __init__(self, *, action=DISCARD, reason="small_face",
                 person="P1", score=0.8, second=0.2):
        self.action = action
        self.reason = reason
        self.person = person
        self.score = score
        self.second = second
        self.decide_calls = 0
        self.admit_calls = 0
        self.provisional_calls = 0

    def decide(self, obs, *, local_id=1, camera_id="", session_key=""):
        self.decide_calls += 1
        return IdentityDecision(
            self.action, self.reason, person=None,
            session_key=session_key, score=0.0, second=0.0, representative=obs)

    def _score(self, obs):
        return SimpleNamespace(
            person=self.person, best_score=self.score,
            second_score=self.second, scores={self.person: self.score})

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

    def permite_prioridad(self, p):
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


def _cand(frame_idx=0, *, frame_ts=1000.0, cam="17"):
    return FrameCandidate(
        candidate_id=f"evt:c{frame_idx}", event_id="evt", local_id=1,
        camera_id=cam, frame_idx=frame_idx, frame_ts=frame_ts,
        bucket_idx=0)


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
        identity=identity, resource_governor=gov,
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


# -------------------------------------------------------- §7 tests F11A

def test_rescue_se_encola_aunque_la_pista_ya_publico_sin_rostro(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=2, stream_hq_enabled=False)
    w, sink, ident = _worker(tmp_path, cfg)
    w._handle(_cand(0), w._test_img, _face(), 0)
    # Frame 0 publica sin_rostro (la pista ya tiene clave aplicada) y solo
    # tiene 1 recorte -> skipped low_material, contado.
    assert len([c for c in sink.calls if c.get("sin_rostro")]) == 1
    st = w.stats()["rescue"]
    assert st["considered"] == 1
    assert st["skipped"]["low_material"] == 1
    assert st["queued"] == 0
    # Frame 1 misma pista: el sink devolvería duplicate para sin_rostro, pero
    # el rescate se evalúa ANTES (C1) y encola con 2 recortes.
    w._handle(_cand(1), w._test_img, _face(1.0, 0.0), 1)
    assert _wait(lambda: w.stats()["rescue"]["done"] >= 1)
    st = w.stats()["rescue"]
    assert st["considered"] == 2
    assert st["queued"] == 1
    assert st["started"] == 1 and st["done"] == 1
    assert st["matched"] == 1
    assert st["funnel"]["invariants"]["considered_ok"] is True
    assert st["funnel"]["invariants"]["complete_ok"] is True
    # Solo un avistamiento sin_rostro publicado (idempotencia del sink) y una
    # publicación de rescate con clave con generación.
    assert len([c for c in sink.calls if c.get("sin_rostro")]) == 1
    resc = sink.rescue_calls()
    assert len(resc) == 1
    assert resc[0]["key"] == "rescue:g1:1:17:0"
    assert resc[0]["person"] == "P1"


def test_rescue_con_un_solo_recorte_y_low_material_no_silencioso(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=2)
    w, sink, ident = _worker(tmp_path, cfg)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    frame = (np.full((40, 40, 3), 80, np.uint8), _kps(), 1000.0)
    dec = IdentityDecision(DISCARD, "small_face")
    w._rescue_maybe(dec, obs, "1:17:5", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[60, 60, 120, 120],
                    ts=1000.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["considered"] == 1 and st["queued"] == 0
    assert st["skipped"]["low_material"] == 1

    # Con rescue_min_frames=1 el mismo único recorte sí se encola (sin piso
    # duro max(2,...)).
    cfg2 = _cfg(rescue_min_frames=1)
    w2, sink2, ident2 = _worker(tmp_path / "w2", cfg2)
    w2._rescue_queue_obj().pause("manual")   # observar el encolado sin correr
    w2._rescue_maybe(dec, obs, "1:17:6", camera_id="17", local_id=1,
                     event_id="evt", frame_idx=0, bbox=[60, 60, 120, 120],
                     ts=1000.0, material=[frame])
    st2 = w2.stats()["rescue"]
    assert st2["queued"] == 1 and st2["skipped"]["low_material"] == 0
    assert st2["queue"]["pending"] == 1 and st2["queue"]["paused"] is True
    w2._rescue_queue_obj().resume()
    w2._rescue_pump()
    assert _wait(lambda: w2.stats()["rescue"]["done"] == 1)
    st2 = w2.stats()["rescue"]
    assert st2["matched"] == 1
    assert st2["funnel"]["invariants"]["complete_ok"] is True


def test_rescue_independiente_de_hq(tmp_path, monkeypatch):
    cfg = _cfg(stream_hq_enabled=False, rescue_min_frames=2)
    w, sink, ident = _worker(tmp_path, cfg)
    w._handle(_cand(0), w._test_img, _face(), 0)
    assert w._hq_frames == {}
    assert "1:17:0" in w._rescue_material
    assert len(w._rescue_material["1:17:0"]) == 1
    crop, kps, ts = w._rescue_material["1:17:0"][0]
    assert crop.shape[:2] >= (16, 16)
    assert kps.shape == (5, 2) and np.isfinite(kps).all()
    assert ts == 1000.0


def test_rescue_motivos_defer_calidad(tmp_path, monkeypatch):
    obs = SimpleNamespace(embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))
    frame = (np.full((40, 40, 3), 80, np.uint8), _kps(), 1000.0)
    for reason in ("accumulating:3", "candidate_pending",
                   "small_face_existing"):
        cfg = _cfg(rescue_min_frames=1)
        w, sink, ident = _worker(tmp_path / reason, cfg)
        w._rescue_queue_obj().pause("manual")
        dec = IdentityDecision("defer", reason)
        w._rescue_maybe(dec, obs, "1:17:7", camera_id="17", local_id=1,
                        event_id="evt", frame_idx=0, bbox=[0, 0, 40, 40],
                        ts=1000.0, material=[frame])
        st = w.stats()["rescue"]
        assert st["queued"] == 1, reason
        assert st["skipped"]["reason_not_eligible"] == 0
    # Motivo excluido: skipped explícito, nunca return silencioso.
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path / "excl", cfg)
    w._rescue_maybe(IdentityDecision("defer", "profile_known"), obs,
                    "1:17:8", camera_id="17", local_id=1, event_id="evt",
                    frame_idx=0, bbox=[0, 0, 40, 40], ts=1000.0,
                    material=[frame])
    st = w.stats()["rescue"]
    assert st["considered"] == 1 and st["queued"] == 0
    assert st["skipped"]["reason_not_eligible"] == 1


def test_rescue_no_stale_y_last_publish_ts_no_retrocede(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    w._last_publish_ts["17"] = 5000.0
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1
    assert not st["rejected"].get("stale")
    assert w.publish_skipped_stale == 0
    # I6: la publicación late no retrocede el último ts publicado.
    assert w._last_publish_ts["17"] == 5000.0
    assert len(sink.rescue_calls()) == 1


def test_rescue_misma_clave_sidecar_y_sink_key_generacion(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    assert _wait(lambda: len(sink.rescue_calls()) == 1)
    d = sink.rescue_calls()[0]
    assert d["key"] == "rescue:g1:1:17:0"
    assert d["source"] == "rescue" and d["reason"] == "rescue"
    assert d["verdict"] == MATCH and d["person"] == "P1"
    side = build_sidecar(d)
    assert side["clave"] == "g1:1:17:0"      # misma fila que sin_rostro (I1)
    assert side["estado"] == "asignado"
    assert side["source"] == "rescue"
    assert side["person"] == "P1"
    assert side["track_key"] == "1:17:0"


def test_rescue_no_admite_ni_crea_persona(tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    captured = {}
    orig = w._apply_decision

    def spy(decision, ctx):
        captured["decision"] = decision
        captured["ctx"] = dict(ctx)
        return orig(decision, ctx)

    w._apply_decision = spy
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    assert captured["decision"].action == MATCH
    assert captured["decision"].reason == "rescue"
    assert captured["decision"].person == "P1"
    assert not getattr(captured["decision"], "candidates", [])
    ctx = captured["ctx"]
    assert "embedding" not in ctx            # I4: no admite en galería
    assert ctx["late"] is True
    assert ctx["source"] == "rescue"
    assert ctx["sin_rostro"] is False
    assert ident.admit_calls == 0
    assert ident.provisional_calls == 0
    assert w.admitted == 0
    assert w.provisional == 0


def test_rescue_embudo_invariantes_en_worker(tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    w._rescue_queue_obj().pause("manual")
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    dec = IdentityDecision(DISCARD, "small_face")
    # 1) motivo no elegible -> skipped
    w._rescue_maybe(IdentityDecision("defer", "profile_cascade"),
                    obs, "1:17:1", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[0, 0, 40, 40],
                    ts=1000.0, material=[frame])
    # 2) sin embedding -> skipped
    obs_no_emb = SimpleNamespace(embedding=None)
    w._rescue_maybe(dec, obs_no_emb, "1:17:2", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[0, 0, 40, 40],
                    ts=1000.0, material=[frame])
    # 3) sin material -> skipped
    w._rescue_maybe(dec, obs, "1:17:3", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[0, 0, 40, 40],
                    ts=1000.0, material=[])
    # 4) elegible -> queued (en pausa manual, aún sin started)
    w._rescue_maybe(dec, obs, "1:17:4", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[60, 60, 120, 120],
                    ts=1000.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["considered"] == 4
    assert st["queued"] == 1
    assert sum(st["skipped"].values()) == 3
    assert st["skipped"]["reason_not_eligible"] == 1
    assert st["skipped"]["no_embedding"] == 1
    assert st["skipped"]["no_material"] == 1
    assert st["funnel"]["invariants"]["considered_ok"] is True
    w._rescue_queue_obj().resume()
    w._rescue_pump()
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    inv = st["funnel"]["invariants"]
    assert st["started"] == 1 and st["matched"] == 1
    assert inv["considered_ok"] and inv["started_ok"] and inv["done_ok"]
    assert inv["terminal_ok"] and inv["complete_ok"]


def test_rescue_carga_relativa_en_worker(tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1, rescue_max_load=1.0)
    w, sink, ident = _worker(tmp_path, cfg)
    w._rescue_queue_obj().pause("manual")
    monkeypatch.setattr("motor.core.rescue_policy.os.getloadavg",
                        lambda: (70.0, 70.0, 70.0))
    monkeypatch.setattr("motor.core.rescue_policy.os.cpu_count",
                        lambda: 128)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    dec = IdentityDecision(DISCARD, "small_face")
    w._rescue_maybe(dec, obs, "1:17:1", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[60, 60, 120, 120],
                    ts=1000.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["queued"] == 1 and st["skipped"]["load"] == 0
    # ratio alto -> skipped{load}, no return silencioso
    monkeypatch.setattr("motor.core.rescue_policy.os.cpu_count",
                        lambda: 16)
    w._rescue_maybe(dec, obs, "1:17:2", camera_id="17", local_id=1,
                    event_id="evt", frame_idx=0, bbox=[60, 60, 120, 120],
                    ts=1000.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["queued"] == 1 and st["skipped"]["load"] == 1
    assert st["funnel"]["invariants"]["considered_ok"] is True


def test_rescue_pausa_governor_y_reanuda_pendientes_worker(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    gov = Gov(max_priority=8)
    w, sink, ident = _worker(tmp_path, cfg, gov=gov)
    w._rescue_queue_obj().pause("manual")
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    w._rescue_queue_obj().resume()
    # CPU crítica: governor F2 deniega prioridad 7 -> cola pausada, sigue pendiente
    gov.max_priority = 4
    w._rescue_pump()
    st = w.stats()["rescue"]
    assert st["queued"] == 1 and st["started"] == 0
    assert st["queue"]["pending"] == 1 and st["queue"]["paused"] is True
    assert st["queue"]["pause_reason"] == "governor"
    # Vuelve NORMAL: se reanudan los pendientes automáticamente.
    gov.max_priority = 8
    w._rescue_pump()
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["started"] == 1 and st["matched"] == 1
    assert st["queue"]["pending"] == 0
    assert st["funnel"]["invariants"]["complete_ok"] is True


def test_rescue_reintento_limitado_y_no_duplica_publicacion(
        tmp_path, monkeypatch):
    calls = {"n": 0}

    def flaky_reembed(img, kps):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("caída transitoria")
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(model_mod, "reembed_face", flaky_reembed)
    cfg = _cfg(rescue_min_frames=1, rescue_max_retries=1)
    w, sink, ident = _worker(tmp_path, cfg)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1
    assert st["retries"] == 1
    assert st["started"] == 1 and st["queued"] == 1
    assert st["funnel"]["invariants"]["complete_ok"] is True
    assert len(sink.rescue_calls()) == 1

    # Recuperación tras "reinicio" del worker (otra instancia, mismo sink):
    # la misma evidencia no se publica dos veces (I2).
    w2, _sink2, ident2 = _worker(tmp_path / "w2", cfg, sink=sink)
    w2._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                     camera_id="17", local_id=1, event_id="evt",
                     frame_idx=0, bbox=[60, 60, 120, 120], ts=1000.0,
                     material=[frame])
    assert _wait(lambda: w2.stats()["rescue"]["done"] == 1)
    st2 = w2.stats()["rescue"]
    assert st2["matched"] == 0
    assert st2["rejected"].get("sink:duplicate") == 1
    assert len(sink.rescue_calls()) == 1


def test_rescue_ttl_descarta_peticion_y_registra_causa(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1, rescue_max_age_s=5.0)
    w, sink, ident = _worker(tmp_path, cfg, clock=Clock(1000.0))
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 900.0)
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=900.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["considered"] == 1 and st["queued"] == 0
    assert st["skipped"]["ttl"] == 1
    assert st["funnel"]["invariants"]["considered_ok"] is True


def test_rescue_policy_material_acotado_y_copiado(tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    img = w._test_img
    for i in range(6):
        w._remember_rescue_material("1:17:0", img, _face(), (60, 60, 120, 120))
        assert len(w._rescue_material["1:17:0"]) <= 4
    # Las copias no referencian el buffer vivo.
    crop, kps, ts = w._rescue_material["1:17:0"][0]
    before = crop.copy()
    img[:] = 0
    assert np.array_equal(crop, before)
    assert crop.shape[:2] >= (16, 16) and kps.shape == (5, 2)
    # Material de 256 pistas como máximo (I5).
    for i in range(300):
        w._remember_rescue_material(f"1:17:{i+1}", img, _face(),
                                    (60, 60, 120, 120))
    assert len(w._rescue_material) <= 256


def test_rescue_no_bloquea_captura_y_recupera(tmp_path, monkeypatch):
    import threading
    started = threading.Event()
    gate = threading.Event()

    def slow_reembed(img, kps):
        started.set()
        gate.wait(timeout=2.0)
        return np.array([1.0, 0.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(model_mod, "reembed_face", slow_reembed)
    cfg = _cfg(rescue_min_frames=1)
    w, sink, ident = _worker(tmp_path, cfg)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32),
        sharpness=80.0, det_score=0.9, face_side=30.0, pose="f",
        yaw=0.0, pitch=0.0, key="evt:0:0")
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    t0 = time.time()
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    elapsed = time.time() - t0
    # El hilo de captura no espera al rescate (presupuesto separado).
    assert elapsed < 0.5
    assert _wait(lambda: started.is_set(), timeout=1.0)
    st = w.stats()["rescue"]
    assert st["queued"] == 1 and st["started"] == 1 and st["done"] == 0
    gate.set()
    assert _wait(lambda: w.stats()["rescue"]["done"] == 1)
    st = w.stats()["rescue"]
    assert st["matched"] == 1
    assert st["funnel"]["invariants"]["complete_ok"] is True
    assert len(sink.rescue_calls()) == 1


def test_rescue_saturacion_governor_no_rompe_y_no_silencia(
        tmp_path, monkeypatch):
    cfg = _cfg(rescue_min_frames=1)
    gov = Gov(max_priority=4)
    w, sink, ident = _worker(tmp_path, cfg, gov=gov)
    obs = SimpleNamespace(
        embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))
    frame = (np.full((60, 60, 3), 100, np.uint8), _kps(), 1000.0)
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[60, 60, 120, 120], ts=1000.0, material=[frame])
    st = w.stats()["rescue"]
    assert st["queued"] == 0 and st["skipped"]["governor"] == 1
    assert w.rescue_governor_skipped == 1
    assert st["funnel"]["invariants"]["considered_ok"] is True
