"""V4.4 — Integridad de identidad asistida por HQ (HQ01-HQ18) y
cuarentena/consolidación (ID01-ID18).

Cada test representa un defecto concreto del plan V4.4 y su corrección, con
prueba positiva y negativa cuando procede. Usa componentes REALES
(AutonomousIdentityService, _Session, HQCaptureManager._Session, functions de
consolidar_nacidos, helpers del InferenceWorker) con material sintético.
"""
from __future__ import annotations

import base64
import collections
import json
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.identity_service import (
    AutonomousIdentityService, Observation, _Session)
from motor.core.store import FaceStore


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(a))
    return a / n if n > 0 else a


class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32) for k, v in encs.items()}
        self._ver = 1

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))

    def version(self):
        return self._ver

    def bump(self):
        self._ver += 1


def _obs(vec, side=80.0, sharp=200.0, det=1.0, ts=100.0, key="k"):
    return Observation(embedding=_unit(vec), sharpness=float(sharp),
                       det_score=float(det), face_side=float(side),
                       ts=float(ts), key=str(key), pose="frontal")


def _worker_stub(cfg):
    from motor.stream_inference_worker import InferenceWorker
    w = InferenceWorker.__new__(InferenceWorker)
    w._base_cfg = cfg
    w._tls = threading.local()
    w._hq_identity_pending = collections.OrderedDict()
    return w


def _emb_row(vec, side=60.0, cam="15", pose="frontal", ts=None):
    raw = np.asarray(vec, dtype=np.float32).tobytes()
    return {"ts": ts if ts is not None else time.time(), "side": side,
            "camera_id": cam, "pose": pose,
            "emb": base64.b64encode(raw).decode("ascii")}


def _write_evidence(root, local, persons):
    d = os.path.join(root, "motor", "identity_evidence")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{local}.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "local_id": local, "persons": persons}, fh)
    import motor.consolidar_nacidos as cn
    cn._EVIDENCE_CACHE.clear()


# ===========================================================================
# U03 — IDENTIDAD ASISTIDA POR HQ (HQ01-HQ18)
# ===========================================================================

def test_HQ01_flags_off_comportamiento_anterior():
    cfg = Config()
    # V4.5 F09: el flag se activa globalmente; se prueba el camino OFF
    # explicitamente para comprobar compatibilidad con la version anterior.
    cfg.hq_identity_assist = False
    assert cfg.hq_assist_wait_birth_s == 4.0
    assert cfg.hq_assist_max_age_s == 10.0
    assert cfg.hq_assist_require_same_track is True
    w = _worker_stub(cfg)
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    assert w._hq_birth_defer_active("1:15:7", _obs([1, 0, 0, 0], side=20)) is False


def test_HQ02_dos_sujetos_no_comparten_decision():
    w = _worker_stub(Config())
    # Dos caras en el recorte HQ, la bbox mapeada cubre solo la primera.
    f1 = SimpleNamespace(bbox=(100, 100, 140, 140))
    f2 = SimpleNamespace(bbox=(600, 600, 640, 640))
    img = SimpleNamespace(shape=(1080, 1920, 3))
    ctx = {"ref_size": [640, 360], "bbox": [30, 30, 55, 55]}
    # Escala 640->1920 (x3) y 360->1080 (x3): bbox -> (90,90,165,165) (centro f1).
    assert w._select_hq_face([f1, f2], ctx, img) == 0
    # Sin info para verificar con varias caras -> ambiguo -> None.
    assert w._select_hq_face([f1, f2], {"ref_size": None, "bbox": None},
                             img) is None
    # Una sola cara -> se acepta.
    assert w._select_hq_face([f1], ctx, img) == 0
    # Sesión con dos sujetos distintos -> confirm_with_hq NO confirma.
    store = _MiniStore({"P1": [_unit([1, 0, 0, 0])],
                        "P2": [_unit([0, 1, 0, 0])]})
    svc = AutonomousIdentityService(store, Config(), clock=lambda: 100.0)
    s1 = _Session(key="1:15:7", local_id=1, camera_id="15",
                  created=90.0, last=99.0)
    s1.person = "P1"
    s2 = _Session(key="1:15:7", local_id=1, camera_id="15",
                  created=90.0, last=99.0)
    s2.person = "P2"
    svc._sessions["1:15:7"] = [s1, s2]
    res = svc.confirm_with_hq(_obs([1, 0, 0, 0]), session_key="1:15:7",
                              idempotency_key="e1:1:1:15:7")
    assert res["status"] == "rejected"


def test_HQ03_dos_eventos_misma_camara_no_se_mezclan():
    from motor.core.hq_capture import _Session as HqSession
    s = HqSession(camera_id="15", local_id=1, url="rtsp://h/cam",
                  roi=None, deadline=1000.0, stop=threading.Event())
    # Evento 1 solicita HQ en t=100 (ventana 3 s -> vence 103).
    s.add_context({"event_id": "e1", "session_key": "1:15:1"}, now=100.0,
                  window=3.0)
    assert s.active_context(100.5)["event_id"] == "e1"
    # Evento 2 (distinto) solicita HQ antes de vencer el 1 -> AMBIGUO.
    s.add_context({"event_id": "e2", "session_key": "1:15:2"}, now=101.0,
                  window=3.0)
    assert s.active_context(101.5) is None
    # Pasado el vencimiento del evento 1 solo queda el 2 (no se sobrescribió
    # ni se aplicó el contexto nuevo a material del evento 1).
    assert s.active_context(103.5)["event_id"] == "e2"


def test_HQ04_cambio_contexto_operacion_pendiente():
    from motor.core.hq_capture import _Session as HqSession
    s = HqSession(camera_id="15", local_id=1, url="rtsp://h/cam",
                  roi=None, deadline=1000.0, stop=threading.Event())
    s.add_context({"event_id": "e1", "session_key": "1:15:1"}, now=10.0,
                  window=2.0)
    assert s.active_context(11.0)["session_key"] == "1:15:1"
    # Nueva petición del MISMO evento refresca su plazo (no ambiguous).
    s.add_context({"event_id": "e1", "session_key": "1:15:1"}, now=11.5,
                  window=2.0)
    assert s.active_context(12.5)["session_key"] == "1:15:1"
    # Un contexto distinto en vuelo -> sin confirmación (None).
    s.add_context({"event_id": "e2", "session_key": "1:15:2"}, now=12.6,
                  window=2.0)
    assert s.active_context(12.7) is None


def test_HQ05_solicitud_rechazada_no_aplaza():
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 5.0
    w = _worker_stub(cfg)
    for reason in ("governor", "paused", "budget", "disabled", None):
        w._hq_note_request("1:15:9", _obs([1, 0, 0, 0], side=20), reason)
        assert w._hq_birth_defer_active("1:15:9",
                                        _obs([1, 0, 0, 0], side=20)) is False
    # Solo una petición ADMITIDA habilita el diferimiento.
    w._hq_note_request("1:15:9", _obs([1, 0, 0, 0], side=20), "started")
    assert w._hq_birth_defer_active("1:15:9",
                                    _obs([1, 0, 0, 0], side=20)) is True


def test_HQ06_respuesta_tardia_rechazada_por_max_age():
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
        broker=_Broker(), supervisor=_Sup(), _capture_cfg=lambda: _Cfg(),
        _hq_seq=0, _hq_counts=None)
    ctx_viejo = {"session_key": "1:15:7", "event_id": "e1",
                 "ts": time.time() - 100.0, "camera_id": "15"}
    StreamRunner._on_hq_frame(fake, "15", 1, time.time(), b"jpg",
                              None, ctx_viejo)
    cand = fake.supervisor.cand
    # V4.6 A13: con la asistencia HQ activa, un fotograma asociado a un pase
    # cuyo contexto caducó se DESCARTA: no se reutiliza como pase nuevo.
    assert cand is None


def _svc_with_confirmed_session(vec=None):
    v = _unit(vec if vec is not None else [1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    cfg = Config()
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0)
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    return svc, s, v


def test_HQ07_respuesta_duplicada_idempotente():
    svc, s, v = _svc_with_confirmed_session()
    o = _obs(v, side=120.0, sharp=300.0, key="hq1")
    r1 = svc.confirm_with_hq(o, session_key="1:15:7",
                             idempotency_key="e1:5:1:15:7")
    assert r1["status"] == "confirmed"
    c1 = int(getattr(svc, "hq_confirm_confirmed", 0))
    r2 = svc.confirm_with_hq(o, session_key="1:15:7",
                             idempotency_key="e1:5:1:15:7")
    assert r2["status"] == "duplicate"
    # Un duplicado no vuelve a confirmar ni a publicar.
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == c1
    assert r2.get("decision") is None


def test_HQ08_timeout_sin_material_libera_espera(monkeypatch):
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w = _worker_stub(cfg)
    fake = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["now"])
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is True
    # Vence el plazo: no hay espera indefinida; la política normal decide.
    fake["now"] = 1005.0
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is False
    assert "1:15:7" not in w._hq_identity_pending


def test_HQ09_reinicio_con_operaciones_pendientes():
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w1 = _worker_stub(cfg)
    w1._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    # Tras un reinicio el registro en memoria está vacío -> no espera infinita.
    w2 = _worker_stub(cfg)
    assert w2._hq_birth_defer_active("1:15:7",
                                     _obs([1, 0, 0, 0], side=20)) is False


def test_HQ10_cancelacion_al_desactivar_flag():
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    w = _worker_stub(cfg)
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is True
    # Desactivar el flag cancela el diferimiento.
    cfg.hq_identity_assist = False
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is False


def test_HQ11_resultado_persistido_una_sola_vez():
    svc, s, v = _svc_with_confirmed_session()
    o = _obs(v, side=120.0, sharp=300.0, key="hq1")
    r1 = svc.confirm_with_hq(o, session_key="1:15:7",
                             idempotency_key="e1:1:1:15:7")
    assert r1["status"] == "confirmed" and r1["decision"] is not None
    assert str(r1["decision"].action) == "reinforce"
    # Un segundo HQ del mismo pase no duplica el refuerzo/publicación.
    r2 = svc.confirm_with_hq(o, session_key="1:15:7",
                             idempotency_key="e1:1:1:15:7")
    assert r2["status"] == "duplicate" and r2["decision"] is None


def test_HQ12_original_intacto_tras_fallo():
    svc, s, v = _svc_with_confirmed_session()
    before = {c: len(svc.store.person_encodings(c))
              for c in svc.store.persons()}
    # Embedding que NO coincide -> rechazo: no se crea ni modifica identidad.
    o = _obs([0, 1, 0, 0], side=120.0, sharp=300.0, key="hq2")
    res = svc.confirm_with_hq(o, session_key="1:15:7",
                              idempotency_key="e1:2:1:15:7")
    assert res["status"] == "rejected"
    assert s.person == "P1"
    after = {c: len(svc.store.person_encodings(c))
             for c in svc.store.persons()}
    assert after == before


def test_HQ13_sin_cambios_identidad_ante_ambiguedad():
    svc, s, v = _svc_with_confirmed_session()
    s.published_rank = (9999.0, 9999.0)  # no debería mejorar
    matched0 = int(getattr(svc, "matched", 0))
    # Sesión sin persona -> no_session (nunca nace por HQ).
    empty = AutonomousIdentityService(
        _MiniStore({"P1": [v]}), Config(), clock=lambda: 100.0)
    res = empty.confirm_with_hq(_obs(v), session_key="1:15:Z",
                                idempotency_key="e:9:1:15:Z")
    assert res["status"] == "no_session"
    assert res.get("decision") is None
    assert int(getattr(empty, "matched", 0)) == matched0


def test_HQ14_espera_cero_no_difiere():
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 0.0
    w = _worker_stub(cfg)
    w._hq_note_request("1:15:7", _obs([1, 0, 0, 0], side=20), "started")
    assert w._hq_birth_defer_active("1:15:7",
                                    _obs([1, 0, 0, 0], side=20)) is False
    assert not w._hq_identity_pending


def test_HQ15_dos_plazos_distintos_vencen_distinto(monkeypatch):
    fake = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["now"])
    cfg2 = Config(); cfg2.hq_identity_assist = True
    cfg2.hq_assist_wait_birth_s = 2.0
    cfg10 = Config(); cfg10.hq_identity_assist = True
    cfg10.hq_assist_wait_birth_s = 10.0
    w2 = _worker_stub(cfg2)
    w10 = _worker_stub(cfg10)
    w2._hq_note_request("k", _obs([1, 0, 0, 0], side=20), "active")
    w10._hq_note_request("k", _obs([1, 0, 0, 0], side=20), "active")
    fake["now"] = 1005.0
    assert w2._hq_birth_defer_active("k", _obs([1, 0, 0, 0], side=20)) is False
    assert w10._hq_birth_defer_active("k", _obs([1, 0, 0, 0], side=20)) is True


def test_HQ16_precedencia_entorno_sobre_env(tmp_path, monkeypatch):
    # .env pide el flag ON; el entorno del proceso (systemd) lo fuerza OFF.
    (tmp_path / ".env").write_text("RF_HQ_IDENTITY_ASSIST=1\n", encoding="utf-8")
    monkeypatch.setenv("RF_HQ_IDENTITY_ASSIST", "0")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.hq_identity_assist is False
    # Sin override de entorno, manda .env.
    monkeypatch.delenv("RF_HQ_IDENTITY_ASSIST", raising=False)
    cfg2 = Config.from_env(str(tmp_path))
    assert cfg2.hq_identity_assist is True


def test_HQ17_no_cuenta_confirmacion_sin_resultado_durable():
    svc, s, v = _svc_with_confirmed_session()
    # Rechazo (bajo umbral) NO cuenta confirmación.
    res = svc.confirm_with_hq(_obs([0, 1, 0, 0]), session_key="1:15:7",
                              idempotency_key="e1:3:1:15:7")
    assert res["status"] == "rejected"
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 0
    # Duplicado tampoco cuenta como nueva confirmación.
    o = _obs(v, side=120.0, sharp=300.0, key="hq3")
    r1 = svc.confirm_with_hq(o, session_key="1:15:7",
                             idempotency_key="dup")
    assert r1["status"] == "confirmed"
    n = int(getattr(svc, "hq_confirm_confirmed", 0))
    svc.confirm_with_hq(o, session_key="1:15:7", idempotency_key="dup")
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == n


def test_HQ18_fallo_no_contamina_siguiente():
    import motor.core.identity_service as ids
    svc, s, v = _svc_with_confirmed_session()
    # Simular una excepción en la comprobación de la 1ª operación.
    orig = svc._score_person
    calls = {"n": 0}

    def boom(obs, person):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("fallo simulado")
        return orig(obs, person)
    svc._score_person = boom
    r1 = svc.confirm_with_hq(_obs(v, key="h1"), session_key="1:15:7",
                             idempotency_key="only1")
    r2 = svc.confirm_with_hq(_obs(v, side=120.0, sharp=300.0, key="h2"),
                             session_key="1:15:7", idempotency_key="only2")
    assert r1["status"] == "rejected"
    assert r2["status"] == "confirmed"


# ===========================================================================
# U04 — CUARENTENA Y CONSOLIDACIÓN (ID01-ID18)
# ===========================================================================

def _cfg_purity(veto=False):
    cfg = Config()
    cfg.purity_audit = True
    cfg.purity_quarantine = True
    cfg.purity_quarantine_veto = veto
    return cfg


def test_ID01_cuarentena_simple(monkeypatch):
    store = _MiniStore({"A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])],
                        "B": [_unit([0, 0, 1, 0]), _unit([0, 0, 0, 1])]})
    svc = AutonomousIdentityService(store, _cfg_purity(False),
                                    clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    out = svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert "A" not in out and "B" in out


def test_ID02_cuarentena_y_baja_coherencia_simultaneas(monkeypatch):
    # U04.01: la ficha del top-1 con coherencia baja NO desaparece antes del
    # veto; se marca como vetada y NO cede el match al 2º.
    store = _MiniStore({"A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])],
                        "B": [_unit([0, 0, 1, 0]), _unit([0, 0, 0, 1])]})
    cfg = _cfg_purity(True)
    cfg.identity_gallery_min_coherence = 0.30
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: True)
    monkeypatch.setattr(gh, "coherence", lambda st, c: 0.05 if c == "A" else 0.9)
    out = svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert "A" in out  # no desaparece silenciosamente
    assert svc._purity_top_vetoed() is True


def test_ID03_post_veto_con_una_candidata_valida(monkeypatch):
    # U04.02: sin residuo del veto anterior.
    store = _MiniStore({"A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])],
                        "C": [_unit([0, 0, 1, 0]), _unit([0, 0, 0, 1])]})
    svc = AutonomousIdentityService(store, _cfg_purity(True),
                                    clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert svc._purity_top_vetoed() is True
    # Segunda evaluación con UNA candidata válida: el veto no debe persistir.
    svc._drop_magnet({"C": 0.70})
    assert svc._purity_top_vetoed() is False


def test_ID04_post_veto_con_ranking_vacio(monkeypatch):
    store = _MiniStore({"A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])]})
    svc = AutonomousIdentityService(store, _cfg_purity(True),
                                    clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: True)
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    svc._drop_magnet({"A": 0.90, "B": 0.60})
    assert svc._purity_top_vetoed() is True
    svc._drop_magnet({})
    assert svc._purity_top_vetoed() is False


def test_ID05_excepcion_durante_evaluacion(monkeypatch):
    # 4 encodings por ficha para que se evalúe la coherencia (U04.01/02).
    store = _MiniStore({
        "A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0]),
              _unit([0, 0, 1, 0]), _unit([0, 0, 0, 1])],
        "B": [_unit([1, 1, 0, 0]), _unit([0, 1, 1, 0]),
              _unit([0, 0, 1, 1]), _unit([1, 0, 0, 1])]})
    svc = AutonomousIdentityService(store, _cfg_purity(True),
                                    clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: True)

    def boom(*a, **k):
        raise RuntimeError("coherencia rota")
    monkeypatch.setattr(gh, "coherence", boom)
    svc.cfg.identity_gallery_min_coherence = 0.30
    out = svc._drop_magnet({"A": 0.9, "B": 0.6})
    # La excepción no rompe la decisión y no deja veto residual.
    assert "A" in out and "B" in out
    assert svc._purity_top_vetoed() is False


def test_ID06_cache_puntuaciones_cambio_version():
    store = _MiniStore({"P": [_unit([1, 0, 0, 0])]})
    cfg = Config()
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    o = _obs([1, 0, 0, 0])
    r1 = svc._score(o)
    # La galería cambia de versión -> se recalcula (no se sirve la caché vieja).
    store.bump()
    store._encs["P"] = np.asarray([_unit([0, 1, 0, 0])], dtype=np.float32)
    r2 = svc._score(o)
    assert float(r1.best_score) != float(r2.best_score)


def test_ID07_evaluaciones_concurrentes_independientes(monkeypatch):
    store = _MiniStore({"A": [_unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])],
                        "B": [_unit([0, 0, 1, 0]), _unit([0, 0, 0, 1])]})
    svc = AutonomousIdentityService(store, _cfg_purity(True),
                                    clock=lambda: 100.0)
    import motor.core.gallery_health as gh
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    res = {}

    def set_veto():
        svc._drop_magnet({"A": 0.9, "B": 0.6})
        res["t1"] = svc._purity_top_vetoed()

    def no_veto():
        # Hilo distinto: su estado thread-local no se contamina con el otro.
        svc._drop_magnet({"B": 0.6})
        res["t2"] = svc._purity_top_vetoed()

    t1 = threading.Thread(target=set_veto)
    t1.start(); t1.join()
    t2 = threading.Thread(target=no_veto)
    t2.start(); t2.join()
    assert res["t1"] is True
    assert res["t2"] is False


def test_ID08_historica_grande_actual_pequena_conservadora(tmp_path):
    import motor.consolidar_nacidos as cn
    now = time.time()
    _write_evidence(str(tmp_path), 1, {
        # Histórico grande (antiguo) + observación actual pequeña.
        "S": [_emb_row(_unit([1, 0, 0, 0]), side=90.0, ts=now - 3600),
              _emb_row(_unit([1, 0, 0, 0]), side=25.0, ts=now)],
        "D": [_emb_row(_unit([1, 0, 0, 0]), side=80.0, ts=now)],
    })
    cfg = Config()
    cfg.consolidate_min_face_side = 40.0
    cfg.merge_side_moving = True
    # La observación que motiva (actual) es pequeña -> NO se fusiona.
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is False
    # Sin dato de evidencia reciente (solo sin ts) -> se retiene (False).
    _write_evidence(str(tmp_path), 1, {
        "S": [{"side": 90.0, "camera_id": "15", "pose": "frontal"}],
        "D": [_emb_row(_unit([1, 0, 0, 0]), side=80.0, ts=now)],
    })
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is False


def test_ID09_destino_sospechoso_info_incompleta_no_fusiona(tmp_path):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0)],
        "D": [_emb_row(v, side=80.0)],
    })
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    cfg = Config()
    cfg.merge_impure_dst_guard = True

    # La comprobación de pureza LANZA -> se trata como sospechosa y, al no
    # haber vecino fuerte suficiente (1 plantilla), se RETIENE.
    orig = gh.purity_suspect

    def boom(*a, **k):
        raise RuntimeError("pureza no verificable")
    try:
        gh.purity_suspect = boom
        logs = []
        ok = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=logs.append, cfg=cfg)
        assert ok is False
        assert any("RETENIDA" in l for l in logs)
    finally:
        gh.purity_suspect = orig


def test_ID10_destino_sospechoso_evidencia_aislada(tmp_path):
    import motor.consolidar_nacidos as cn
    v = _unit([1, 0, 0, 0])
    # Una sola evidencia fuerte (aislada) no basta como vecino fuerte.
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0)],
        "D": [_emb_row(v, side=80.0)],
    })
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1,
                                        "S", "D", Config()) is False
    # Sin orientación frontal tampoco cuenta como vecino fuerte.
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v, side=80.0, pose="perfil")],
        "D": [_emb_row(v, side=80.0, pose="perfil"),
              _emb_row(v, side=90.0, pose="perfil")],
    })
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1,
                                        "S", "D", Config()) is False


def _singleton_store():
    v = _unit([1, 0, 0, 0])
    return v, _MiniStore({"A": [v], "B": [v]})
def test_ID11_contradiccion_entre_evidencias(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    v, store = _singleton_store()
    _write_evidence(str(tmp_path), 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")],
    })
    cfg = Config(); cfg.merge_singleton_same_cam = True
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    # Historial con coocurrencia demostrada (mismo fotograma) A y B.
    rows = [
        {"person": "A", "camera_id": "15", "event_id": "e1", "frame_idx": 1,
         "ts": 100.0, "bbox": [0, 0, 10, 10]},
        {"person": "B", "camera_id": "15", "event_id": "e1", "frame_idx": 1,
         "ts": 100.0, "bbox": [100, 100, 110, 110]},
    ]
    pairs = cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                            {"A", "B"}, set(), rows)
    assert ["A", "B"] not in pairs


def test_ID12_dos_fichas_presentes_simultaneamente(tmp_path, monkeypatch):
    # Igual que la coocurrencia dura: nunca se fusionan dos caras en el mismo
    # fotograma. Se comprueba que el bloqueo local (recalculado desde rows)
    # impide el par aunque `never_blocked` venga vacío.
    import motor.consolidar_nacidos as cn
    v, store = _singleton_store()
    _write_evidence(str(tmp_path), 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")],
    })
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    cfg = Config(); cfg.merge_singleton_same_cam = True
    rows = [
        {"person": "A", "camera_id": "15", "event_id": "e9", "frame_idx": 7,
         "ts": 500.0, "bbox": [0, 0, 10, 10]},
        {"person": "B", "camera_id": "15", "event_id": "e9", "frame_idx": 7,
         "ts": 500.0, "bbox": [50, 50, 60, 60]},
    ]
    pairs = cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                            {"A", "B"}, set(), rows)
    assert pairs == []


def test_ID13_bloqueo_manual(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    v, store = _singleton_store()
    _write_evidence(str(tmp_path), 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")],
    })
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    cfg = Config(); cfg.merge_singleton_same_cam = True
    rows = [{"ts": 1.0}]  # historial presente sin contradicciones
    never = {frozenset(("A", "B"))}  # bloqueo manual/externo
    pairs = cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                            {"A", "B"}, never, rows)
    assert ["A", "B"] not in pairs


def test_ID14_historial_de_pases_no_disponible(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    v, store = _singleton_store()
    _write_evidence(str(tmp_path), 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")],
    })
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    cfg = Config(); cfg.merge_singleton_same_cam = True
    # Sin historial no se pueden verificar contradicciones -> retener.
    assert cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                           {"A", "B"}, set(), []) == []
    assert cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                           {"A", "B"}, set(), None) == []


def test_ID15_flags_off_comportamiento_anterior(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    # merge_side_moving OFF -> máximo del par (comportamiento previo).
    now = time.time()
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(_unit([1, 0, 0, 0]), side=90.0, ts=now - 3600),
              _emb_row(_unit([1, 0, 0, 0]), side=25.0, ts=now)],
        "D": [_emb_row(_unit([1, 0, 0, 0]), side=80.0, ts=now)],
    })
    cfg = Config(); cfg.consolidate_min_face_side = 40.0
    cfg.merge_side_moving = False
    assert cn._merge_face_quality_ok(str(tmp_path), 1, "S", "D", cfg) is True
    # impure_dst_guard OFF -> no retiene aunque el destino sea impuro.
    cfg2 = Config(); cfg2.merge_impure_dst_guard = False
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: True
        logs = []
        cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                       log=logs.append, cfg=cfg2)
        # Con la guarda OFF NO se retiene por destino impuro (comportamiento
        # previo: la fusión sigue adelante).
        assert not any("RETENIDA" in l for l in logs)
    finally:
        gh.purity_suspect = orig


def test_ID16_fallo_escritura_auditoria_no_rompe(tmp_path):
    # Un fallo al escribir el registro de retención no debe propagarse.
    import motor.consolidar_nacidos as cn
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_impure_dst_guard = True
    import motor.core.gallery_health as gh
    orig = gh.purity_suspect
    orig_open = open

    def bad_open(path, *a, **k):
        if str(path).endswith("merges_retenidas.jsonl"):
            raise OSError("disco lleno")
        return orig_open(path, *a, **k)
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        import builtins
        builtins.open = bad_open
        ok = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=lambda *a: None, cfg=cfg)
        assert ok is False
    finally:
        import builtins
        builtins.open = orig_open
        gh.purity_suspect = orig


def test_ID17_repeticion_idempotente_retenida(tmp_path):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_impure_dst_guard = True
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        r1 = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=lambda *a: None, cfg=cfg)
        r2 = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=lambda *a: None, cfg=cfg)
        assert r1 is False and r2 is False
    finally:
        gh.purity_suspect = orig


def test_ID18_sin_mutaciones_tras_operacion_retenida(tmp_path):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    before = {
        "dst": len(store.person_encodings("D")),
        "src": len(store.person_encodings("S")),
        "persons": sorted(store.persons()),
    }
    cfg = Config(); cfg.merge_impure_dst_guard = True
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        ok = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                            log=lambda *a: None, cfg=cfg)
        assert ok is False
    finally:
        gh.purity_suspect = orig
    after = {
        "dst": len(store.person_encodings("D")),
        "src": len(store.person_encodings("S")),
        "persons": sorted(store.persons()),
    }
    assert after == before
