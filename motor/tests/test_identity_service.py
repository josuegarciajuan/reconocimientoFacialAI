"""Tests del servicio de identidad autónoma (sin modelos ni disco)."""
from __future__ import annotations

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import (
    DEFER,
    DISCARD,
    MATCH,
    PROVISIONAL,
    REINFORCE,
    AutonomousIdentityService,
    Observation,
    cosine,
)


def _unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


class FakeStore:
    """Galería mínima: persona -> lista de embeddings."""

    def __init__(self, persons: dict | None = None):
        self._p = {k: [np.asarray(e, dtype=np.float32).reshape(-1) for e in v]
                   for k, v in (persons or {}).items()}

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        enc = self._p.get(cod)
        if not enc:
            return None
        return {"encodings": enc, "poses": [None] * len(enc),
                "quality": [0.0] * len(enc)}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += d


def _cfg(**kw):
    cfg = Config()
    cfg.identity_min_sharpness = 25.0
    cfg.identity_min_face_side = 40.0
    cfg.identity_min_det_score = 0.55
    cfg.identity_session_cos = 0.42
    cfg.identity_session_ttl_s = 120.0
    cfg.identity_session_min_obs = 2
    cfg.identity_excellent_sharpness = 60.0
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, sharpness=35.0, det=0.9, side=100.0, ts=1000.0, key="k"):
    return Observation(embedding=emb, sharpness=sharpness, det_score=det,
                       face_side=side, ts=ts, key=key, camera_id="17")


def _service(store=None, cfg=None, clock=None, codes=None):
    codes = list(codes or ["NUEVA1", "NUEVA2", "NUEVA3"])
    it = iter(codes)
    return AutonomousIdentityService(
        store if store is not None else FakeStore(),
        cfg or _cfg(),
        clock=clock or Clock(),
        code_factory=lambda: next(it),
    )


# -- calidad ---------------------------------------------------------------

def test_low_sharpness_is_discarded():
    svc = _service()
    d = svc.decide(_obs(_unit(1, 0, 0), sharpness=5.0), local_id=1, camera_id="17")
    assert d.action == DISCARD and d.reason == "low_sharpness"
    assert svc.stats()["discard_reasons"]["low_sharpness"] == 1


def test_small_face_is_discarded():
    svc = _service()
    d = svc.decide(_obs(_unit(1, 0, 0), side=10.0), local_id=1, camera_id="17")
    assert d.action == DISCARD and d.reason == "small_face"


def test_low_det_score_is_discarded():
    svc = _service()
    d = svc.decide(_obs(_unit(1, 0, 0), det=0.2), local_id=1, camera_id="17")
    assert d.action == DISCARD and d.reason == "low_det_score"


# -- match -----------------------------------------------------------------

def test_secure_match_does_not_create_identity():
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    svc = _service(store=store)
    d = svc.decide(_obs(_unit(1, 0, 0.02)), local_id=1, camera_id="17")
    assert d.action == MATCH and d.person == "P1"
    assert svc.stats()["matched"] == 1
    assert svc.stats()["provisional_created"] == 0


# -- provisional -----------------------------------------------------------

def test_empty_gallery_needs_two_compatible_observations():
    svc = _service()
    d1 = svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    assert d1.action == DEFER
    d2 = svc.decide(_obs(_unit(1, 0.05, 0)), local_id=1, camera_id="17")
    assert d2.action == PROVISIONAL and d2.person == "NUEVA1"
    assert d2.observations == 2
    assert svc.stats()["provisional_created"] == 1


def test_excellent_single_observation_creates_identity():
    svc = _service()
    d = svc.decide(_obs(_unit(0, 1, 0), sharpness=75.0),
                   local_id=1, camera_id="17")
    assert d.action == PROVISIONAL and d.person == "NUEVA1"


def test_incompatible_observations_never_group():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    d = svc.decide(_obs(_unit(0, 1, 0)), local_id=1, camera_id="17")
    assert d.action == DEFER and d.observations == 1
    # Dos personas distintas: no se crea identidad cruzada.
    assert svc.stats()["provisional_created"] == 0


def test_two_people_same_camera_create_two_identities():
    svc = _service(codes=["A", "B"])
    for _ in range(2):
        svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    for _ in range(2):
        svc.decide(_obs(_unit(0, 1, 0)), local_id=1, camera_id="17")
    assert svc.stats()["provisional_created"] == 2


def test_reinforce_same_identity_when_quality_improves():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0), sharpness=30.0), local_id=1, camera_id="17")
    d2 = svc.decide(_obs(_unit(1, 0, 0), sharpness=35.0), local_id=1, camera_id="17")
    assert d2.action == PROVISIONAL
    d3 = svc.decide(_obs(_unit(1, 0, 0), sharpness=50.0), local_id=1, camera_id="17")
    assert d3.action == REINFORCE and d3.person == d2.person
    # Una observación peor NO publica de nuevo.
    d4 = svc.decide(_obs(_unit(1, 0, 0), sharpness=31.0), local_id=1, camera_id="17")
    assert d4.action == DEFER and d4.person == d2.person


def test_session_key_separates_cameras():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    d = svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="24")
    assert d.action == DEFER and d.observations == 1


def test_local_id_isolation():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    d = svc.decide(_obs(_unit(1, 0, 0)), local_id=2, camera_id="17")
    assert d.action == DEFER


# -- cierre y expiración ---------------------------------------------------

def test_close_promotes_ready_session():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    svc.decide(_obs(_unit(1, 0, 0)), local_id=1, camera_id="17")
    out = svc.close("1:17")
    assert out == []          # ya se había promovido al llegar la 2ª


def test_close_resolves_instead_of_discarding():
    """2026-12-07: cerrar una sesión sin match ya NO crea persona.

    La evidencia queda como candidato (`late_birth_suppressed`); nacerá una
    única vez si la persona reaparece. El comportamiento antiguo (alta al
    cerrar) se conserva con `identity_late_birth_policy="always"`.
    """
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0), sharpness=26.0), local_id=1, camera_id="17")
    out = svc.close("1:17")
    assert out == []
    assert svc.stats()["provisional_created"] == 0
    assert svc.stats()["late_birth_suppressed"] == 1
    assert svc.stats()["candidates_active"] == 1


def test_close_con_politica_always_mantiene_el_alta_antigua():
    svc = _service(cfg=_cfg(identity_late_birth_policy="always"))
    svc.decide(_obs(_unit(1, 0, 0), sharpness=26.0), local_id=1, camera_id="17")
    out = svc.close("1:17")
    assert len(out) == 1 and out[0].reason == "late_new"
    assert svc.stats()["late_resolved"] == 1


def test_close_promotes_excellent_single():
    svc = _service()
    svc.decide(_obs(_unit(1, 0, 0), sharpness=26.0), local_id=1, camera_id="17")
    svc._sessions["1:17"][0].observations[0] = _obs(_unit(1, 0, 0), sharpness=90.0)
    out = svc.close("1:17")
    assert len(out) == 1 and out[0].action == PROVISIONAL


def test_expired_session_is_resolved_not_lost():
    """Una sesión que caduca ya no se tira: queda como candidato (2026-12-07).

    No se publica una persona por una observación aislada; la evidencia se
    conserva para confirmar cuando reaparezca."""
    clock = Clock()
    svc = _service(clock=clock)
    svc.decide(_obs(_unit(1, 0, 0), sharpness=30.0, ts=1000.0),
               local_id=1, camera_id="17")
    clock.advance(500)
    svc.decide(_obs(_unit(0, 1, 0), ts=clock.t), local_id=1, camera_id="17")
    st = svc.stats()
    assert st["late_birth_suppressed"] == 1
    assert st["candidates_active"] == 1
    assert st["pending_publications"] == 0
    assert st["discard_reasons"].get("expired") is None
    assert st["sessions_active"] == 1


def test_excellent_single_promotes_immediately():
    svc = _service()
    d = svc.decide(_obs(_unit(1, 0, 0), sharpness=90.0), local_id=1, camera_id="17")
    assert d.action == PROVISIONAL
    assert svc.stats()["provisional_created"] == 1


# -- utilidades ------------------------------------------------------------

def test_cosine_handles_unormed_and_zero():
    assert cosine([1, 0, 0], [2, 0, 0]) == 1.0
    assert cosine([1, 0, 0], [0, 1, 0]) == 0.0
    assert cosine([0, 0, 0], [1, 0, 0]) == 0.0
    assert cosine([1, 0], [1, 0, 0]) == 0.0


def test_stats_shape():
    svc = _service()
    st = svc.stats()
    for k in ("matched", "provisional_created", "provisional_reinforced",
              "reinforce_skipped", "deferred", "discarded",
              "discard_reasons", "sessions_active"):
        assert k in st


# -- anti-duplicados: caras pequeñas (2026-12-03) ---------------------------

def test_small_face_with_secure_candidate_matches_and_creates_nothing():
    """Cara < match_min_side con match CONTUNDENTE: se asigna a la persona.

    2026-12-04 (decisión de producto): antes se difería y el pase se perdía.
    Sigue sin crear identidad nueva (era la causa del 93 % de los duplicados).
    """
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    svc = _service(store=store, cfg=_cfg(identity_min_face_side=30.0))
    d = svc.decide(_obs(_unit(1, 0, 0.01), side=30.0), local_id=1, camera_id="21")
    assert d.action == MATCH
    assert d.reason == "match_small_secure"
    assert d.person == "P1"
    assert svc.stats()["provisional_created"] == 0
    assert svc.stats()["small_face_matched"] == 1
    # Aunque lleguen más observaciones pequeñas de la misma pista, no nace nada.
    for _ in range(3):
        svc.decide(_obs(_unit(1, 0.01, 0), side=30.0), local_id=1, camera_id="21",
                   session_key="1:21:7")
    assert svc.close("1:21:7") == []
    assert svc.stats()["provisional_created"] == 0


def test_small_face_block_legacy_flag_still_blocks_creation():
    """Con RF_IDENTITY_SMALL_FACE_MATCH=0 se conserva el comportamiento previo:
    el match seguro en cara pequeña NO se publica y la pista queda bloqueada."""
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    svc = _service(store=store, cfg=_cfg(identity_min_face_side=30.0,
                                        identity_small_face_match=False))
    d = svc.decide(_obs(_unit(1, 0, 0.01), side=30.0), local_id=1, camera_id="21")
    assert d.action == DEFER
    assert d.reason == "small_face_existing"
    assert svc.stats()["small_face_blocked"] == 1
    assert svc.stats()["provisional_created"] == 0


def test_small_face_with_only_uncertain_candidate_keeps_session():
    """Sin evidencia segura no se bloquea: la sesión sigue acumulando."""
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    svc = _service(store=store, cfg=_cfg(identity_min_face_side=30.0))
    # 0.45 contra P1: dentro de la banda de match pero por debajo de secure.
    obs = _obs(_unit(1, 2.0, 0), side=30.0)
    d = svc.decide(obs, local_id=1, camera_id="21")
    assert d.action == DEFER
    assert d.reason != "small_face_existing"
    assert svc.stats()["small_face_blocked"] == 0


def test_excellent_sharpness_needs_big_enough_face():
    """El atajo de 'una observación excelente' exige cara >= match_min_side.

    Con caras de 30 px la nitidez no discrimina (medido en producción: mínimo
    62 y mediana 2206 frente a umbrales 25/60) y creaba identidad con una sola
    foto.
    """
    svc = _service(cfg=_cfg(identity_min_face_side=30.0))
    d = svc.decide(_obs(_unit(0, 1, 0), sharpness=90.0, side=30.0),
                   local_id=1, camera_id="17")
    assert d.action == DEFER
    assert svc.stats()["provisional_created"] == 0
    # La misma nitidez con una cara grande sí basta (comportamiento previo).
    svc2 = _service()
    d2 = svc2.decide(_obs(_unit(0, 1, 0), sharpness=90.0, side=100.0),
                     local_id=1, camera_id="17")
    assert d2.action == PROVISIONAL


def test_sharpness_norm_used_for_excellence():
    svc = _service()
    obs = Observation(embedding=_unit(0, 1, 0), sharpness=90.0,
                      sharpness_norm=10.0, face_side=100.0, ts=1000.0)
    d = svc.decide(obs, local_id=1, camera_id="17")
    assert d.action == DEFER


def test_blocked_session_ready_is_false():
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    svc = _service(store=store, cfg=_cfg(identity_min_face_side=30.0))
    key = "1:21:9"
    # 1ª: abre sesión (score en banda, no seguro).
    svc.decide(_obs(_unit(1, 2.0, 0), side=30.0), local_id=1, camera_id="21",
               session_key=key)
    assert svc._sessions.get(key)
    # 2ª: la misma pista ve un match seguro -> se asigna (no crea identidad) y
    # la sesión no puede promover nada.
    d = svc.decide(_obs(_unit(1, 0, 0), side=30.0), local_id=1, camera_id="21",
                   session_key=key)
    assert d.action == MATCH and d.person == "P1"
    assert not any(s.person is None and s.ready(svc.cfg)
                   for s in svc._sessions.get(key, []))


def test_small_face_kept_as_evidence_instead_of_discarded():
    cfg = _cfg(identity_min_face_side=40.0, identity_keep_small_faces=True)
    svc = _service(cfg=cfg)
    d = svc.decide(_obs(_unit(1, 0, 0), side=28.0), local_id=1, camera_id="17")
    assert d.action != DISCARD
    assert svc.stats()["small_face_kept"] == 1


def test_small_face_late_match_needs_consensus():
    """Una sola cara pequeña no puede resolverse como late_match."""
    store = FakeStore({"P1": [_unit(1, 0, 0)]})
    cfg = _cfg(identity_min_face_side=16.0, identity_match_min_side=40.0,
               identity_birth_min_side=24.0,
               identity_small_face_consensus_obs=3,
               identity_late_birth_policy="always")
    svc = _service(store=store, cfg=cfg)
    for _ in range(1):
        svc.decide(_obs(_unit(1, 0, 0.01), side=30.0), local_id=1,
                   camera_id="17", session_key="1:17:1")
    # La sesión debe resolverse; con una sola observación pequeña no hay match.
    out = svc.close("1:17")
    assert not any(d.action == MATCH and d.reason == "late_match" for d in out)
