"""A1/A3/B: grupos de duplicados, poses y publicación fallida (2026-12-04).

Cubren los fallos medidos en producción:
  - 115 de 202 nacimientos tenían un candidato >= match y fallaban por MARGEN
    porque el 2º era otra copia del mismo individuo (58: 0.46/0.46).
  - Una cara de perfil entraba en la galería como si fuera frontal.
  - Si el sink no aplicaba el alta, la sesión se quedaba apuntando a un código
    inexistente (sesión fantasma).
"""
from __future__ import annotations

import threading
import time

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import (
    DEFER,
    MATCH,
    PROVISIONAL,
    REINFORCE,
    AutonomousIdentityService,
    Observation,
)
from motor.stream_inference_worker import InferenceWorker, should_admit

DIM = 64


def _e(idx: int, noise: float = 0.0, seed: int = 0) -> np.ndarray:
    v = np.zeros(DIM, dtype=np.float32)
    v[idx] = 1.0
    if noise:
        v += np.random.default_rng(seed).standard_normal(DIM).astype(np.float32) * noise
    return v / np.linalg.norm(v)


def _mix(base: np.ndarray, other: np.ndarray, cos: float) -> np.ndarray:
    v = cos * base + float(np.sqrt(max(0.0, 1.0 - cos * cos))) * other
    return v / np.linalg.norm(v)


class FakeStore:
    def __init__(self, persons: dict | None = None):
        self._p = {k: [np.asarray(e, dtype=np.float32) for e in v]
                   for k, v in (persons or {}).items()}

    def persons(self):
        return list(self._p)

    def person(self, cod):
        enc = self._p.get(cod)
        if enc is None:
            return None
        return {"encodings": enc, "poses": [None] * len(enc),
                "quality": [1.0] * len(enc), "added_at": [0.0] * len(enc)}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None


class FakeSink:
    def __init__(self, status="applied", on_apply=None):
        self.status = status
        self.calls = []
        self.on_apply = on_apply

    def apply(self, d):
        if self.on_apply is not None:
            self.on_apply(d)
        self.calls.append(d)
        return self.status


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.identity_score_mode = "centroid"
    cfg.centroid_match_threshold = 0.40
    cfg.centroid_secure_threshold = 0.52
    cfg.centroid_margin = 0.05
    cfg.centroid_admission_cosine = 0.40
    cfg.identity_session_min_obs = 2
    cfg.identity_session_cos = 0.55
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.0
    # Desactiva el atajo "una observación excelente basta" para que los tests
    # dependan del nº de observaciones (no de la nitidez sintética).
    cfg.identity_excellent_sharpness = 1e9
    cfg.identity_match_min_side = 40.0
    cfg.identity_dup_group = True
    cfg.identity_dup_group_cos = 0.50
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, *, yaw=0.0, pitch=0.0, side=120.0, ts=1000.0,
         sharpness=200.0):
    return Observation(embedding=emb, sharpness=sharpness, det_score=0.95,
                       face_side=side, yaw=yaw, pitch=pitch, ts=ts,
                       key="k", camera_id="21")


def _svc(store, cfg, codes=("NUEVA1", "NUEVA2", "NUEVA3")):
    it = iter(codes)
    return AutonomousIdentityService(
        store, cfg, clock=Clock(), code_factory=lambda: next(it))


# --------------------------------------------------------------------------
# A1 — grupo de duplicados
# --------------------------------------------------------------------------

def test_uncertain_entre_copias_del_mismo_individuo_es_match_no_copia_nueva():
    base = _e(0)
    # Dos copias del MISMO individuo (centroides ~idénticos), una con más
    # evidencia; A es el canónico.
    store = FakeStore({
        "COPIA_A": [base, _e(0, noise=0.01, seed=1)],
        "COPIA_B": [_e(0, noise=0.01, seed=2)],
    })
    cfg = _cfg()
    svc = _svc(store, cfg)
    # Query a ~0.45 de ambas copias: >= match (0.40) pero < secure (0.52) y sin
    # margen entre ellas -> antes: `uncertain` -> nueva persona.
    q = _mix(base, _e(1), 0.45)
    d = svc.decide(_obs(q), local_id=1, camera_id="21")
    assert d.action == MATCH
    assert d.reason == "dup_group"
    assert d.person == "COPIA_A"          # canónico: más encodings
    assert svc.dup_group_matches == 1
    assert svc.provisional_created == 0


def test_uncertain_entre_individuos_distintos_no_se_fusiona():
    base = _e(0)
    # Dos individuos DISTINTOS, ambos a ~0.45 del query (parecido sin margen):
    # se mantiene la política conservadora (no se asigna ni se crea todavía).
    a = _mix(base, _e(1), 0.45)
    b = _mix(base, _e(2), 0.45)
    store = FakeStore({"P1": [a], "P2": [b]})
    svc = _svc(store, _cfg())
    q = _mix(base, _e(3), 0.45)
    d = svc.decide(_obs(q), local_id=1, camera_id="21")
    assert d.action == DEFER
    assert svc.dup_group_matches == 0


def test_dup_group_se_puede_desactivar():
    base = _e(0)
    store = FakeStore({"A": [base], "B": [_e(0, noise=0.01, seed=1)]})
    cfg = _cfg(identity_dup_group=False)
    svc = _svc(store, cfg)
    d = svc.decide(_obs(_mix(base, _e(1), 0.45)), local_id=1, camera_id="21")
    assert d.action == DEFER


# --------------------------------------------------------------------------
# B — poses
# --------------------------------------------------------------------------

def test_perfil_no_hace_match_ni_contamina_y_puede_nacer_perfil_only():
    """Un perfil NO hace match por cara, pero tampoco se descarta: con evidencia
    sostenida nace `perfil_only` (sin encoding de cara)."""
    store = FakeStore({})
    cfg = _cfg(identity_profile_min_obs=3, identity_profile_min_track_s=2.0)
    svc = _svc(store, cfg)
    q = _e(3)
    acts = []
    for i in range(4):
        acts.append(svc.decide(_obs(q, yaw=85.0, ts=1000.0 + i), local_id=1,
                               camera_id="21").action)
    assert acts[0] == DEFER
    assert PROVISIONAL in acts
    assert svc.profile_created == 1


def test_perfil_con_candidato_plausible_no_crea_fantasma():
    """Personas 2 y 6 de la captura del 2026-12-04 eran fantasmas de perfil de
    alguien ya existente: si la cara tiene candidato plausible, no se crea."""
    base = _e(0)
    store = FakeStore({"P1": [base]})
    cfg = _cfg(identity_profile_min_obs=3, identity_profile_min_track_s=2.0)
    svc = _svc(store, cfg)
    q = _mix(base, _e(1), 0.55)
    acts = [svc.decide(_obs(q, yaw=85.0, ts=1000.0 + i), local_id=1,
                       camera_id="21").action for i in range(6)]
    assert svc.profile_created == 0
    assert PROVISIONAL not in acts


def test_perfil_no_genera_identidad_de_cara_sin_observaciones_suficientes():
    store = FakeStore({})
    cfg = _cfg(identity_profile_min_obs=3)
    svc = _svc(store, cfg)
    q = _e(3)
    assert svc.decide(_obs(q, yaw=85.0), local_id=1,
                      camera_id="21").action == DEFER
    assert svc.provisional_created == 0


def test_frontal_hace_match_normal():
    base = _e(0)
    store = FakeStore({"P1": [base]})
    svc = _svc(store, _cfg())
    d = svc.decide(_obs(_mix(base, _e(1), 0.80), yaw=5.0),
                   local_id=1, camera_id="21")
    assert d.action == MATCH and d.person == "P1"


# --------------------------------------------------------------------------
# A3 — sesión fantasma y candado
# --------------------------------------------------------------------------

class FakeBroker:
    def __init__(self, items):
        self.items = list(items)

    def pop(self):
        return self.items.pop(0) if self.items else None

    def pending(self):
        return len(self.items)


class FakeSup:
    def complete_with(self, release, candidate):
        release(candidate)


def _cand(cid="evt:c0", idx=0):
    from motor.core.pipeline_contracts import FrameCandidate
    return FrameCandidate(candidate_id=cid, camera_id="21", event_id="evt",
                          frame_idx=idx, frame_ts=time.time(), local_id=1, bucket_idx=0)


def _worker(tmp_path, store, sink, faces, cfg=None):
    cfg = cfg or _cfg()
    face = faces[0]

    class _Face:
        embedding = face
        bbox = (0, 0, 120, 120)
        det_score = 0.95

    return InferenceWorker(
        broker=FakeBroker([_cand("evt:c0", 0), _cand("evt:c1", 1)]),
        supervisor=FakeSup(),
        buffer_for=lambda c: type("B", (), {"jpeg": b"j"})(),
        release=lambda c: None,
        store=store, cfg=cfg, sink=sink, local_id=1,
        review_root=str(tmp_path),
        analyze_fn=lambda img: [_Face()],
        decode_fn=lambda j: "img",
        crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"bytes",
        identity=None,
    )


def test_sink_fallido_no_deja_sesion_fantasma(tmp_path):
    """Si la publicación no se aplica, la provisional se revierte y una
    observación posterior no 'refuerza' un código inexistente."""
    store = FakeStore({})
    sink = FakeSink(status="error")
    cfg = _cfg(identity_session_min_obs=1)
    w = _worker(tmp_path, store, sink, [_e(0)], cfg=cfg)
    w.process_once()
    assert w.identity.provisional_created == 0
    assert w.identity.reverted == 1
    # No hay persona huérfana en la galería.
    assert store.persons() == []


def test_candado_evita_dos_provisionales_de_la_misma_pista(tmp_path):
    """Dos hilos con la misma cara: el candado serializa decisión y publicación;
    la segunda observación REFUERZA en vez de crear otra identidad."""
    store = FakeStore({})
    gate = threading.Event()
    entered = threading.Event()

    def _on_apply(_d):
        entered.set()
        gate.wait(2.0)

    sink = FakeSink(on_apply=_on_apply)
    cfg = _cfg(identity_session_min_obs=1)
    w = _worker(tmp_path, store, sink, [_e(0)], cfg=cfg)

    t1 = threading.Thread(target=w.process_once)
    t1.start()
    assert entered.wait(2.0)
    t2 = threading.Thread(target=w.process_once)
    t2.start()
    gate.set()
    t1.join(5.0)
    t2.join(5.0)

    assert w.identity.provisional_created == 1
    assert w.provisional == 1
    assert w.reinforced + w.deferred + w.identity.reinforce_skipped >= 1


# --------------------------------------------------------------------------
# A4 — admisión de refuerzos
# --------------------------------------------------------------------------

def test_admision_verificada_salta_low_cos_pero_no_el_margen():
    """2026-12-04: la pista verificada salta el coseno contra la propia persona
    (poses nuevas) pero NO el margen frente a otras personas: era la puerta por
    la que una cara gris contaminaba una galería y el error se retroalimentaba."""
    cfg = _cfg()
    base = _e(0)
    other = _e(1)
    store = FakeStore({"P1": [base], "P2": [other]})
    # Casi idéntica a OTRA persona: el margen debe bloquearla aunque la pista
    # esté verificada.
    ok, reason = should_admit(store, "P1", other, 200.0, 120.0, cfg,
                              session_verified=True)
    assert not ok and reason == "no_margin"
    # Ortogonal a ambas: `low_cos` se salta por ser pista verificada y el margen
    # se cumple (0.0 - 0.0 = 0 >= margin? no) -> usamos un embedding con algo de
    # parecido propio y nada con el resto.
    near_own = _mix(base, _e(5), 0.10)
    ok2, reason2 = should_admit(store, "P1", near_own, 200.0, 120.0, cfg,
                                session_verified=True)
    assert ok2 and reason2 == "ok"
    ok3, reason3 = should_admit(store, "P1", near_own, 200.0, 120.0, cfg)
    assert not ok3 and reason3 == "low_cos"


# --------------------------------------------------------------------------
# 2026-12-04: nacimiento de caras pequeñas y match contundente
# --------------------------------------------------------------------------

def test_cara_pequena_no_nace_con_evidencia_minima():
    """Una cara < birth_min_side no crea identidad con 2 observaciones: era el
    origen del 42 % de las personas duplicadas (cámaras 17/18/21)."""
    store = FakeStore({})
    cfg = _cfg(identity_session_min_obs=2, identity_birth_min_side=40.0,
               identity_birth_min_obs_small=4, identity_birth_min_track_s=3.0)
    svc = _svc(store, cfg)
    q = _e(4)
    for i in range(3):
        d = svc.decide(_obs(q, side=33.0, ts=1000.0 + i), local_id=1,
                       camera_id="18")
        assert d.action == DEFER
    assert svc.provisional_created == 0


def test_cara_pequena_nace_con_evidencia_sostenida():
    store = FakeStore({})
    cfg = _cfg(identity_session_min_obs=2, identity_birth_min_side=40.0,
               identity_birth_min_obs_small=4, identity_birth_min_track_s=3.0)
    svc = _svc(store, cfg)
    q = _e(4)
    acts = [svc.decide(_obs(q, side=33.0, ts=1000.0 + i), local_id=1,
                       camera_id="18").action for i in range(5)]
    assert PROVISIONAL in acts
    assert svc.provisional_created == 1


def test_cara_pequena_con_match_seguro_se_asigna():
    """Decisión de producto: si la cara pequeña hace un match CONTUNDENTE con
    una persona existente, la foto va a su álbum (antes se difería y se perdía)."""
    base = _e(0)
    store = FakeStore({"P1": [base]})
    cfg = _cfg(identity_birth_min_side=40.0)
    svc = _svc(store, cfg)
    d = svc.decide(_obs(_mix(base, _e(1), 0.95), side=33.0),
                   local_id=1, camera_id="21")
    assert d.action == MATCH
    assert d.reason == "match_small_secure"
    assert d.person == "P1"
    assert svc.small_face_matched == 1


def test_modo_blend_usa_peso_de_identidad():
    """El modo por defecto es blend con `identity_centroid_w` (0.5 medido)."""
    cfg = Config()
    assert cfg.identity_score_mode == "blend"
    assert cfg.identity_centroid_w == 0.5
    assert cfg.identity_pose_aware is False


def test_admision_oblicua_no_segura_no_rompe(caplog):
    """Regresión: `_admit(frontal=False, secure=False)` no debe lanzar (el
    typo `indirect_reasons_note` abortaba el resto de `_handle`)."""
    cfg = _cfg()
    store = FakeStore({"P1": [_e(0)]})
    w = InferenceWorker.__new__(InferenceWorker)  # sin modelo ni broker
    w.store = store
    w.cfg = cfg
    w.admission_reasons = {}
    w.admission_skipped = 0
    w.admitted = 0
    w._pose_cache = {}
    w._sil_cache = {}
    w.torso_admitted = 0
    w._admit("P1", _e(0), 200.0, 60.0, bootstrap=False, secure=False,
             camera_id="16", frame_idx=1, frontal=False)
    assert w.admission_reasons.get("not_frontal") == 1
