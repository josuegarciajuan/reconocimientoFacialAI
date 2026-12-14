"""Pool de pendientes global por local (2026-12-10).

Caso real (Josue): dos cámaras con 27 s de margen generaban dos fichas porque
la captura de la primera aún no se había resuelto cuando llegaba la segunda.
El pool compara la observación nueva con TODOS los pendientes del local (no
solo de su cámara); con evidencia combinada se resuelve como UNA identidad.

Cubre:
- candidato en cámara 14 + observación en 17 con evidencia -> un único alta;
- mismo escenario sin evidencia -> siguen pendientes (no se fusionan);
- dos cuerpos a la vez en la MISMA cámara (mismo fotograma, cajas separadas)
  -> NUNCA se unifican aunque la evidencia combinada sea perfecta;
- flag cross-camera OFF -> comportamiento por cámara (regresión);
- sesión abierta de otra cámara -> se funde en una sola identidad (caso real);
- persistencia: ida/vuelta del pool y carga de un estado v1 por cámara.
"""
from __future__ import annotations

import dataclasses

import numpy as np

from motor.core.combined_evidence import same_frame_distinct_bodies
from motor.core.config import Config
from motor.core.identity_service import (
    DEFER,
    PROVISIONAL,
    AutonomousIdentityService,
    Observation,
    _Candidate,
)


def _unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def _face_pair(cos: float):
    """Dos embeddings unitarios con coseno exactamente `cos`."""
    a = _unit(1, 0, 0)
    b = cos * a + float(np.sqrt(max(0.0, 1.0 - cos * cos))) * _unit(0, 1, 0)
    return a, b / np.linalg.norm(b)


def _torso() -> np.ndarray:
    """Descriptor 144-d uniforme: intersección consigo mismo ~1,0."""
    d = np.zeros(144, dtype=np.float32)
    d[:96] = 1.0 / 96.0
    return d


class FakeStore:
    def __init__(self):
        self._p = {}

    def persons(self):
        return list(self._p.keys())

    def person(self, cod):
        return self._p.get(cod)

    def person_encodings(self, cod):
        return None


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
    cfg.combined_require_face = True
    cfg.combined_face_band_min = 0.18
    cfg.combined_torso_min = 0.72
    cfg.combined_sil_min = 0.90
    cfg.pending_pool_cross_camera = True
    cfg.pending_pool_min_signals = 2
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, *, camera_id="17", sharpness=35.0, det=0.9, side=66.0,
         ts=1000.0, key="evt:0:0", bbox=None, torso=None, sil=None,
         pose=None, yaw=0.0, pitch=0.0):
    return Observation(
        embedding=emb, sharpness=sharpness, det_score=det, face_side=side,
        ts=ts, key=key, camera_id=camera_id, bbox=bbox, torso=torso, sil=sil,
        pose=pose, yaw=yaw, pitch=pitch)


def _service(cfg=None, clock=None, codes=None):
    codes = list(codes or ["P1", "P2", "P3"])
    it = iter(codes)
    return AutonomousIdentityService(
        FakeStore(), cfg or _cfg(), clock=clock or Clock(),
        code_factory=lambda: next(it))


def _seed_candidate(svc, emb, *, camera_id="14", key="evt14:0:0",
                    ts=1000.0, torso=None):
    """Una sesión sin match caduca/cierra y queda como candidato del pool."""
    svc.decide(_obs(emb, camera_id=camera_id, key=key, ts=ts,
                    sharpness=26.0, torso=torso),
               local_id=1, camera_id=camera_id)
    assert svc.close(f"1:{camera_id}") == []
    assert svc.stats()["candidates_active"] >= 1
    return [c for c in svc._candidates[1] if c.camera_id == camera_id][-1]


# -- caso real: un único alta ---------------------------------------------

def test_candidato_cam14_y_observacion_cam17_con_evidencia_es_una_identidad():
    clock = Clock()
    svc = _service(clock=clock)
    a, _ = _face_pair(0.25)
    _seed_candidate(svc, a, torso=_torso())

    clock.advance(27.0)
    # Misma persona: cara en banda débil (0,25) + torso idéntico.
    _, b = _face_pair(0.25)
    d = svc.decide(
        _obs(b, camera_id="17", key="evt17:0:0", ts=1000.0 + 27.0,
             torso=_torso()),
        local_id=1, camera_id="17")

    assert d.action == PROVISIONAL
    assert d.observations == 2          # evidencia de las DOS cámaras
    assert svc.stats()["provisional_created"] == 1
    assert svc.stats()["candidate_confirmed"] == 1
    assert svc.stats()["candidates_active"] == 0
    assert svc.stats()["pool_unified"] == 1


def test_sin_evidencia_suficiente_siguen_pendientes():
    clock = Clock()
    svc = _service(clock=clock)
    a, _ = _face_pair(0.25)
    _seed_candidate(svc, a)             # sin torso: solo señal de cara

    clock.advance(27.0)
    _, b = _face_pair(0.25)
    d = svc.decide(
        _obs(b, camera_id="17", key="evt17:0:0", ts=1027.0),
        local_id=1, camera_id="17")

    assert d.action == DEFER
    assert svc.stats()["provisional_created"] == 0
    assert svc.stats()["candidates_active"] == 1
    assert svc.stats()["pool_unified"] == 0


def test_sesion_abierta_de_otra_camara_se_funde_en_una_identidad():
    """Caso medido: cam14 aún sin clasificar cuando llega cam17 (27 s)."""
    clock = Clock()
    svc = _service(clock=clock)
    a, b = _face_pair(0.25)
    svc.decide(_obs(a, camera_id="14", key="evt14:0:0", ts=1000.0,
                    sharpness=26.0, torso=_torso()),
               local_id=1, camera_id="14")

    clock.advance(27.0)
    d = svc.decide(
        _obs(b, camera_id="17", key="evt17:0:0", ts=1027.0, torso=_torso()),
        local_id=1, camera_id="17")

    assert d.action == PROVISIONAL
    assert d.observations == 2
    assert svc.stats()["provisional_created"] == 1
    assert svc.stats()["pool_unified"] == 1
    # La sesión de cam14 se absorbió en la de cam17: no queda pendiente doble.
    assert "1:14" not in svc._sessions
    assert len(svc._sessions["1:17"]) == 1
    # Ya tiene persona: al caducar no nace otra.
    clock.advance(500)
    svc.tick()
    assert svc.stats()["provisional_created"] == 1


# -- guarda: dos cuerpos a la vez en la MISMA cámara ----------------------

def test_dos_cuerpos_en_el_mismo_fotograma_nunca_se_unifican():
    cfg = _cfg()
    a = _obs(_unit(1, 0, 0), camera_id="14", key="evt:7:0",
             bbox=[0, 0, 40, 40], ts=1000.0)
    b = _obs(_unit(0.2, 0.98, 0), camera_id="14", key="evt:7:1",
             bbox=[300, 200, 340, 240], ts=1000.0)
    assert same_frame_distinct_bodies(a, b, cfg) is True
    # Otra cámara o cajas solapadas: no hay prueba de dos cuerpos.
    same_cam_near = _obs(_unit(1, 0, 0), camera_id="14", key="evt:8:0",
                         bbox=[0, 0, 40, 40], ts=1000.0)
    assert same_frame_distinct_bodies(a, same_cam_near, cfg) is False
    other_cam = _obs(_unit(1, 0, 0), camera_id="17", key="evt:7:1",
                     bbox=[300, 200, 340, 240], ts=1000.0)
    assert same_frame_distinct_bodies(a, other_cam, cfg) is False


def test_candidato_y_cara_del_mismo_fotograma_no_se_unifican():
    clock = Clock()
    svc = _service(clock=clock)
    emb = _unit(1, 0, 0)
    _seed_candidate(svc, emb, camera_id="14", key="evt:7:0", torso=_torso())
    # El candidato se sembró sin bbox; se lo damos para probar la guarda.
    svc._candidates[1][0].observations[0] = _obs(
        emb, camera_id="14", key="evt:7:0", bbox=[0, 0, 40, 40],
        sharpness=26.0, torso=_torso())

    # Misma cámara, MISMO fotograma, otra cara al otro lado del frame.
    d = svc.decide(
        _obs(_unit(1, 0, 0), camera_id="14", key="evt:7:1",
             bbox=[300, 200, 340, 240], torso=_torso(), ts=1000.0),
        local_id=1, camera_id="14")

    # El parecido facial sería total, pero son dos cuerpos simultáneos: no se
    # unifican, la observación abre su propia sesión.
    assert d.action == DEFER
    assert svc.stats()["provisional_created"] == 0
    assert svc.stats()["candidates_active"] == 1


# -- flag OFF: comportamiento por cámara (regresión) ----------------------

def test_flag_cross_camera_off_mantiene_comportamiento_por_camara():
    clock = Clock()
    svc = _service(cfg=_cfg(pending_pool_cross_camera=False), clock=clock)
    a, _ = _face_pair(0.25)
    _seed_candidate(svc, a, torso=_torso())

    clock.advance(27.0)
    _, b = _face_pair(0.25)
    d = svc.decide(
        _obs(b, camera_id="17", key="evt17:0:0", ts=1027.0, torso=_torso()),
        local_id=1, camera_id="17")

    assert d.action == DEFER
    assert svc.stats()["provisional_created"] == 0
    assert svc.stats()["candidates_active"] == 1
    assert svc.stats()["pool_unified"] == 0


# -- persistencia ----------------------------------------------------------

def test_persistencia_ida_y_vuelta_del_pool_por_local():
    svc = _service()
    a, _ = _face_pair(0.25)
    cand = _seed_candidate(svc, a, torso=_torso())
    cand.observations[0] = dataclasses.replace(
        _obs(a, camera_id="14", key="evt14:0:0", bbox=[1, 2, 30, 40],
             sharpness=26.0, torso=_torso()),
        frame=b"frame-pesado-no-persistir")

    data = svc.candidates_to_dict()
    assert data["version"] == 2
    assert len(data["candidates"]) == 1
    entry = data["candidates"][0]
    assert entry["local_id"] == 1 and entry["camera_id"] == "14"
    assert entry["observations"][0]["torso"] is not None
    assert entry["observations"][0]["bbox"] == [1.0, 2.0, 30.0, 40.0]
    # Los frames pesados no se serializan en candidatos.
    assert "frame" not in entry["observations"][0]
    assert "crop" not in entry["observations"][0]

    other = _service()
    assert other.load_candidates(data) == 1
    assert other.stats()["candidates_active"] == 1
    cand = other._candidates[1][0]
    assert isinstance(cand, _Candidate)
    assert cand.camera_id == "14"
    assert cand.observations[0].torso is not None
    assert cand.observations[0].bbox == [1.0, 2.0, 30.0, 40.0]
    assert cand.observations[0].frame is None


def test_carga_de_estado_v1_por_camara_no_pierde_candidatos():
    svc = _service()
    a, _ = _face_pair(0.25)
    _seed_candidate(svc, a, camera_id="14", torso=_torso())
    a2, _ = _face_pair(0.25)
    _seed_candidate(svc, _unit(0, 1, 0), camera_id="22", key="evt22:0:0")

    data = svc.candidates_to_dict()
    data["version"] = 1                       # estado viejo: misma forma plana

    restored = _service()
    assert restored.load_candidates(data) == 2
    assert restored.stats()["candidates_active"] == 2
    assert sorted(c.camera_id for c in restored._candidates[1]) == ["14", "22"]
