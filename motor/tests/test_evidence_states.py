"""Tests V3/F8 — separación captura / conservación / identificación.

Cubre los 9 estados de evidencia, el tratamiento por tamaño (16/24/40/56),
borrosas conservadas como pendientes, falso positivo como no rostro, política
1 principal + 3 alternativas + 1 derivado (con original_ref, motivo y limpieza
al cerrar/caducar), recuperación 30→60 px y no creación de identidades desde
evidencia débil.
"""
from __future__ import annotations

import time

import numpy as np

from motor.core.config import Config
from motor.core.identity_service import Observation, AutonomousIdentityService
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.quality_gate import (
    EVIDENCE_STATES,
    EvidenceConservationPolicy,
    EvidenceState,
    classify_evidence_state,
    initial_evidence_state,
    legacy_evidence_state,
    normalize_evidence_state,
    size_treatment,
)
from motor.stream_inference_worker import InferenceWorker, build_sidecar


# ------------------------------------------------------------------ helpers

def _unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


class FakeStore:
    def __init__(self):
        self._p = {}

    def persons(self):
        return list(self._p)

    def person(self, cod):
        return self._p.get(cod)

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encs, *a, **k):
        self._p.setdefault(cod, []).extend(
            [np.asarray(e, dtype=np.float32) for e in encs])


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += d


def _cfg(**kw):
    cfg = Config()
    cfg.evidence_states_v3 = True
    cfg.keep_low_quality = True
    cfg.identity_min_sharpness = 25.0
    cfg.identity_min_face_side = 16.0
    cfg.identity_hard_floor_side = 16.0
    cfg.identity_min_det_score = 0.55
    cfg.identity_min_emb_norm = 0.0
    cfg.identity_match_min_side = 40.0
    cfg.identity_birth_min_side = 40.0
    cfg.identity_birth_min_obs_small = 4
    cfg.identity_birth_min_track_s = 3.0
    cfg.identity_session_min_obs = 2
    cfg.identity_session_ttl_s = 120.0
    cfg.identity_sharpness_normalize = False
    cfg.stream_cascade = False
    cfg.stream_torso_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.identity_evidence = False
    cfg.rescue_enabled = False
    cfg.stream_hq_enabled = False
    cfg.object_registry_suppress = False
    cfg.apariencia_enabled = False
    cfg.busto_enabled = False
    cfg.prefilter_enabled = False
    cfg.facezone_enabled = False
    cfg.body_redetect_enabled = False
    cfg.stream_publish_sin_rostro = True
    cfg.stream_publish_presencia_sin_cara = True
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _obs(emb, *, sharpness=50.0, det=0.9, side=60.0, ts=1000.0, key="k"):
    return Observation(embedding=emb, sharpness=sharpness, det_score=det,
                       face_side=side, ts=ts, key=key, camera_id="17")


def _service(cfg=None, clock=None):
    codes = iter(["NUEVA1", "NUEVA2", "NUEVA3"])
    return AutonomousIdentityService(
        FakeStore(), cfg or _cfg(), clock=clock or Clock(),
        code_factory=lambda: next(codes))


class _Face:
    def __init__(self, bbox=(70, 70, 130, 130), det_score=0.9,
                 embedding=(1.0, 0.0, 0.0)):
        self.bbox = tuple(bbox)
        self.det_score = float(det_score)
        self.embedding = np.asarray(embedding, dtype=np.float32)
        self.pose = None
        self.kps = None


class _Sink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"

    def is_applied(self, key):
        return any(c.get("key") == key for c in self.calls)


class _Sup:
    def complete_with(self, release, cand):
        release(cand)


class _Broker:
    def __init__(self, cands):
        self.cands = list(cands)

    def pop_with_meta(self):
        if not self.cands:
            return None, 0.0
        return self.cands.pop(0), 0.0

    def pending(self):
        return len(self.cands)


class _Buf:
    def __init__(self, jpeg):
        self.jpeg = jpeg


def _const_img():
    return np.full((200, 200, 3), 64, dtype=np.uint8)


def _checker_img():
    img = np.zeros((200, 200, 3), dtype=np.uint8)
    img[::2, ::2] = 255
    img[1::2, 1::2] = 255
    return img


def _worker(tmp_path, cands, cfg, frames, faces_by_frame):
    sink = _Sink()

    def _decode(jpeg):
        return _const_img() if jpeg == b"const" else _checker_img()

    def _buffer_for(c):
        return _Buf(frames.get(c.frame_idx, b"const"))

    def _analyze(img):
        # Identify frame by image type (const vs checker) and return its faces.
        arr = np.asarray(img)
        is_checker = bool(arr.max() > 100)
        return faces_by_frame.get("checker" if is_checker else "const", [])

    w = InferenceWorker(
        broker=_Broker(cands), supervisor=_Sup(),
        buffer_for=_buffer_for, release=lambda c: None,
        store=FakeStore(), cfg=cfg, sink=sink, generation="g1",
        local_id=1, review_root=str(tmp_path),
        analyze_fn=_analyze, decode_fn=_decode,
        crop_fn=lambda i, f: b"crop", encode_fn=lambda i: b"crop",
    )
    return w, sink


def _cand(frame_idx=0, camera_id="17", event_id="evt"):
    return FrameCandidate(
        candidate_id=f"{event_id}:c{frame_idx}", event_id=event_id,
        local_id=1, camera_id=camera_id, frame_idx=frame_idx,
        frame_ts=time.time(), bucket_idx=0)


# --------------------------------------------------------- 8.2 estados/legado

def test_nueve_estados_y_normalizacion_legada():
    assert EVIDENCE_STATES == (
        "DETECTED", "CAPTURED_LOW_QUALITY", "CAPTURED_VALID",
        "PENDING_IMPROVEMENT", "PENDING_CONSENSUS", "CLASSIFIABLE",
        "IDENTIFIED", "UNIDENTIFIED", "REJECTED_NON_FACE")
    assert normalize_evidence_state("captured_low_quality") == \
        EvidenceState.CAPTURED_LOW_QUALITY
    assert normalize_evidence_state("PENDING_IMPROVEMENT") == \
        EvidenceState.PENDING_IMPROVEMENT
    assert normalize_evidence_state(
        "desconocido", default=EvidenceState.DETECTED) == EvidenceState.DETECTED
    assert normalize_evidence_state(None) is None
    # Registros antiguos interpretables sin campo evidence_state.
    assert legacy_evidence_state(estado="asignado", person="P1",
                                 verdict="match").value == "IDENTIFIED"
    assert legacy_evidence_state(estado="tentativo", person="P2",
                                 verdict="provisional").value == "IDENTIFIED"
    assert legacy_evidence_state(estado="sin_rostro", person=None,
                                 reason="sin_cara").value == "REJECTED_NON_FACE"
    assert legacy_evidence_state(estado="sin_rostro", person=None,
                                 reason="low_sharpness",
                                 face_side_px=60).value == "PENDING_IMPROVEMENT"
    assert legacy_evidence_state(estado="sin_rostro", person=None,
                                 reason="small_face",
                                 face_side_px=18).value == "PENDING_IMPROVEMENT"
    assert legacy_evidence_state(estado="sin_rostro", person=None,
                                 reason="small_face",
                                 face_side_px=30).value == "PENDING_CONSENSUS"
    assert legacy_evidence_state(estado="sin_rostro", person=None,
                                 reason="low_det_score",
                                 face_side_px=60).value == "REJECTED_NON_FACE"


# ---------------------------------------------------- 8.3 tamaño y estados

def test_tratamiento_por_tamano_y_no_admite_galeria_por_tamano():
    casos = [
        (15.9, "contextual", "<16", True),
        (16.0, "recover_best_frame", "16-23", False),
        (18.0, "recover_best_frame", "16-23", False),
        (23.9, "recover_best_frame", "16-23", False),
        (24.0, "track_consensus", "24-39", False),
        (30.0, "track_consensus", "24-39", False),
        (39.9, "track_consensus", "24-39", False),
        (40.0, "ordinary", "40-55", False),
        (55.9, "ordinary", "40-55", False),
        (56.0, "full", ">=56", False),
        (90.0, "full", ">=56", False),
    ]
    for side, treat, bucket, contextual in casos:
        p = size_treatment(side)
        assert p.treatment == treat and p.bucket == bucket
        assert p.contextual is contextual
        assert p.auto_identify is False
        # La tabla NO admite a galería solo por tamaño.
        assert p.admits_gallery_by_size is False


def test_clasificacion_cubre_los_nueve_estados():
    # DETECTED
    assert initial_evidence_state(phase="detected", face_side_px=60).state == \
        EvidenceState.DETECTED
    # CAPTURED_LOW_QUALITY (<16 contextual)
    assert initial_evidence_state(phase="captured", face_side_px=12,
                                  sharpness=50).state == \
        EvidenceState.CAPTURED_LOW_QUALITY
    # PENDING_IMPROVEMENT (18 px / borrosa)
    assert initial_evidence_state(phase="captured", face_side_px=18,
                                  sharpness=50).state == \
        EvidenceState.PENDING_IMPROVEMENT
    assert classify_evidence_state(action="discard", reason="low_sharpness",
                                   face_side_px=60, sharpness=5,
                                   det_score=0.9).state == \
        EvidenceState.PENDING_IMPROVEMENT
    # PENDING_CONSENSUS (30 px)
    assert initial_evidence_state(phase="captured", face_side_px=30,
                                  sharpness=50).state == \
        EvidenceState.PENDING_CONSENSUS
    # CAPTURED_VALID / CLASSIFIABLE (40-55 / >=56)
    assert initial_evidence_state(phase="captured", face_side_px=45,
                                  sharpness=50).state == \
        EvidenceState.CAPTURED_VALID
    assert initial_evidence_state(phase="captured", face_side_px=60,
                                  sharpness=50).state == \
        EvidenceState.CLASSIFIABLE
    # IDENTIFIED
    assert classify_evidence_state(action="match", reason="match",
                                   person="P1", face_side_px=60,
                                   sharpness=80, det_score=0.9).state == \
        EvidenceState.IDENTIFIED
    # UNIDENTIFIED
    assert classify_evidence_state(action="discard", reason="no_evidence",
                                   person=None, face_side_px=60,
                                   sharpness=0, det_score=0.9).state == \
        EvidenceState.UNIDENTIFIED
    # REJECTED_NON_FACE (falso positivo por det_score)
    fp = classify_evidence_state(action="discard", reason="low_det_score",
                                 face_side_px=60, sharpness=80,
                                 det_score=0.2)
    assert fp.state == EvidenceState.REJECTED_NON_FACE and fp.keep is False


# ------------------------------------------------- 8.5 política conservación

def test_politica_principal_3_alternativas_1_derivado_y_limpieza():
    cfg = Config()
    cfg.evidence_max_alternatives = 3
    cfg.evidence_max_derived = 1
    cfg.evidence_retention_s = 10.0
    clk = Clock(100.0)
    pol = EvidenceConservationPolicy(cfg, clock=clk)
    p = pol.register("track1", "orig", state="PENDING_CONSENSUS",
                     reason="track_consensus", quality=30.0)
    assert p is not None and p.kind == "principal"
    assert p.original_ref == "orig"
    # 4 alternativas: se conservan 3 y se sustituye la peor (q=10).
    for i, q in enumerate([10.0, 50.0, 20.0, 40.0], 1):
        it = pol.register("track1", f"alt{i}", state="PENDING_IMPROVEMENT",
                          reason="low_sharpness", ts=100.0 + i, quality=q)
        assert it is not None
        assert it.kind == "alternative"
        assert it.original_ref == "orig"
        assert it.reason == "low_sharpness"
        assert it.retention_until == 100.0 + i + 10.0
    snap = pol.snapshot("track1")
    assert len(snap["alternatives"]) == 3
    assert {a["evidence_id"] for a in snap["alternatives"]} == \
        {"alt2", "alt3", "alt4"}
    # Derivado: 1 y el mejor.
    d1 = pol.register("track1", "der1", state="CAPTURED_VALID",
                      reason="rescue", quality=60.0, is_derived=True)
    d2 = pol.register("track1", "der2", state="CAPTURED_VALID",
                      reason="rescue", quality=70.0, is_derived=True)
    assert d1 is not None and d2 is not None
    snap = pol.snapshot("track1")
    assert len(snap["derived"]) == 1 and snap["derived"][0]["evidence_id"] == "der2"
    assert snap["derived"][0]["original_ref"] == "orig"
    assert snap["best"]["evidence_id"] == "der2"
    assert snap["decision_reason"] == "rescue"
    # Un no-rostro no consume la evidencia principal.
    assert pol.register("track1", "fp", state="REJECTED_NON_FACE",
                        reason="low_det_score") is None
    # Cierre de seguimiento: elimina alternativas temporales; conserva original.
    removed = pol.close("track1")
    assert len(removed) == 3
    snap = pol.snapshot("track1")
    assert snap["alternatives"] == []
    assert snap["principal"]["evidence_id"] == "orig"
    assert len(snap["derived"]) == 1
    assert pol.alternatives_removed == 3

    # Caducidad por retención de alternativas.
    cfg2 = Config()
    cfg2.evidence_retention_s = 10.0
    p2 = EvidenceConservationPolicy(cfg2, clock=Clock(200.0))
    p2.register("t2", "p", state="PENDING_CONSENSUS", reason="x", quality=30)
    p2.register("t2", "a1", state="PENDING_IMPROVEMENT", reason="blur",
                ts=200.0, quality=40)
    assert len(p2.snapshot("t2")["alternatives"]) == 1
    assert p2.prune(now=205.0) == []
    expired = p2.prune(now=211.0)
    assert len(expired) == 1 and expired[0].evidence_id == "a1"
    assert p2.snapshot("t2")["alternatives"] == []


# ------------------------------------------------ 8.4 borrosas / débiles

def test_cara_18px_conservada_pendiente_sin_crear_identidad():
    cfg = _cfg(birth_gate=False)
    svc = _service(cfg=cfg)
    d = svc.decide(_obs(_unit(1, 0, 0), sharpness=50, det=0.9, side=18),
                   local_id=1, camera_id="17")
    assert d.action == "defer"
    assert d.evidence_state == "PENDING_IMPROVEMENT"
    assert svc.stats()["provisional_created"] == 0
    # Aunque repita en la misma pista, 18 px no crea identidad (recuperar
    # mejor fotograma; sin bajar umbrales).
    for i in range(5):
        d = svc.decide(_obs(_unit(1, 0, 0), sharpness=50, det=0.9, side=18),
                       local_id=1, camera_id="17")
        assert d.action in ("defer", "discard")
        assert d.evidence_state in ("PENDING_IMPROVEMENT",
                                    "PENDING_CONSENSUS")
    assert svc.stats()["provisional_created"] == 0


def test_cara_borrosa_seguida_de_nitida_no_crea_fantasma():
    cfg = _cfg(birth_gate=False)
    svc = _service(cfg=cfg)
    blur = svc.decide(_obs(_unit(1, 0, 0), sharpness=5, det=0.9, side=60),
                      local_id=1, camera_id="17")
    assert blur.action == "defer"
    assert blur.reason == "blurred_pending_improvement"
    assert blur.evidence_state == "PENDING_IMPROVEMENT"
    assert svc.stats()["provisional_created"] == 0
    sharp = svc.decide(_obs(_unit(1, 0, 0), sharpness=80, det=0.9, side=60),
                       local_id=1, camera_id="17")
    assert sharp.action == "provisional"
    assert sharp.evidence_state == "IDENTIFIED"
    assert svc.stats()["provisional_created"] == 1


def test_falso_positivo_es_rejected_non_face_sin_identidad():
    cfg = _cfg(birth_gate=False)
    svc = _service(cfg=cfg)
    d = svc.decide(_obs(_unit(1, 0, 0), sharpness=80, det=0.2, side=60),
                   local_id=1, camera_id="17")
    assert d.action == "discard"
    assert d.reason == "low_det_score"
    assert d.evidence_state == "REJECTED_NON_FACE"
    assert svc.stats()["provisional_created"] == 0


def test_evidencias_debiles_no_crean_identidades_ficticias():
    cfg = _cfg()
    svc = _service(cfg=cfg)
    for i in range(8):
        svc.decide(_obs(_unit(1, 0, 0), sharpness=5, det=0.9, side=60),
                   local_id=1, camera_id="17")
    for i in range(8):
        svc.decide(_obs(_unit(0, 1, 0), sharpness=50, det=0.9, side=10),
                   local_id=1, camera_id="17")
    st = svc.stats()
    assert st["provisional_created"] == 0
    assert st["candidates_active"] == 0


# ------------------------------------------------ integración worker/sidecar

def test_worker_18px_conserva_principal_y_sidecar(tmp_path):
    cfg = _cfg(identity_min_sharpness=0.0)
    faces = {"const": [_Face(bbox=(10, 10, 28, 28))], "checker": []}
    w, sink = _worker(tmp_path, [_cand(0)], cfg, {0: b"const"}, faces)
    w.process_once()
    assert len(sink.calls) == 1
    d = sink.calls[0]
    assert d["person"] is None and d["sin_rostro"] is True
    assert d["evidence_state"] == "PENDING_IMPROVEMENT"
    assert d["evidence_role"] == "principal"
    assert d["evidence_original_ref"] == d["foto_id"]
    assert d["size_treatment"] == "recover_best_frame"
    side = build_sidecar(d)
    assert side["evidence_state"] == "PENDING_IMPROVEMENT"
    assert side["estado"] == "sin_rostro"  # estado legado intacto
    snap = w._evidence_policy_obj().snapshot(d["evidence_track_key"])
    assert snap["principal"]["evidence_id"] == d["foto_id"]
    assert snap["alternatives"] == []
    assert w.identity.stats()["provisional_created"] == 0


def test_worker_30px_recuperada_a_60px_misma_pista(tmp_path):
    cfg = _cfg(identity_min_sharpness=0.0, birth_gate=False)
    f30 = _Face(bbox=(85, 85, 115, 115))
    f60 = _Face(bbox=(70, 70, 130, 130))
    faces = {"const": [f30], "checker": [f60]}
    w, sink = _worker(tmp_path, [_cand(0), _cand(1)], cfg,
                      {0: b"const", 1: b"checker"}, faces)
    w.process_once()
    assert len(sink.calls) == 1
    first = sink.calls[0]
    assert first["person"] is None
    assert first["evidence_state"] == "PENDING_CONSENSUS"
    assert w.identity.stats()["provisional_created"] == 0
    # Mismo bbox centro → misma pista; la cara de 60 px recupera identidad.
    # Forzamos la misma cara en ambos frames (analyze por imagen).
    w.analyze_low = lambda img: [f30] if np.asarray(img).max() < 100 else [f60]
    w.process_once()
    assert len(sink.calls) == 2
    second = sink.calls[1]
    assert second["person"] is not None
    assert second["evidence_state"] == "IDENTIFIED"
    assert second["evidence_role"] == "alternative"
    assert second["evidence_original_ref"] != second["foto_id"]
    assert w.identity.stats()["provisional_created"] == 1
    snap = w._evidence_policy_obj().snapshot(first["evidence_track_key"])
    assert snap["principal"]["evidence_id"] == first["foto_id"]
    assert len(snap["alternatives"]) >= 1
    assert snap["best"]["meta"]["side"] == 60.0


def test_worker_borrosa_luego_nitida(tmp_path):
    cfg = _cfg(identity_min_sharpness=25.0, identity_excellent_sharpness=60.0,
               birth_gate=False)
    f60 = _Face(bbox=(70, 70, 130, 130))
    faces = {"const": [f60], "checker": [f60]}
    w, sink = _worker(tmp_path, [_cand(0), _cand(1)], cfg,
                      {0: b"const", 1: b"checker"}, faces)
    w.analyze_low = lambda img: [f60]
    w.process_once()
    assert len(sink.calls) == 1
    blur_call = sink.calls[0]
    assert blur_call["evidence_state"] == "PENDING_IMPROVEMENT"
    assert blur_call["reason"] == "blurred_pending_improvement"
    assert w.identity.stats()["provisional_created"] == 0
    w.process_once()
    assert len(sink.calls) == 2
    sharp_call = sink.calls[1]
    assert sharp_call["person"] is not None
    assert sharp_call["evidence_state"] == "IDENTIFIED"
    snap = w._evidence_policy_obj().snapshot(blur_call["evidence_track_key"])
    assert snap["best"]["state"] == "IDENTIFIED"
    assert w.identity.stats()["provisional_created"] == 1


def test_worker_falso_positivo_no_rostro_no_conserva_principal(tmp_path):
    cfg = _cfg(identity_min_sharpness=0.0)
    fp = _Face(bbox=(70, 70, 130, 130), det_score=0.2)
    w, sink = _worker(tmp_path, [_cand(0)], cfg, {0: b"const"},
                      {"const": [fp], "checker": []})
    w.process_once()
    assert len(sink.calls) == 1
    d = sink.calls[0]
    assert d["evidence_state"] == "REJECTED_NON_FACE"
    assert d["evidence_role"] == "rejected"
    assert d["person"] is None
    snap = w._evidence_policy_obj().snapshot(d["evidence_track_key"])
    assert snap["principal"] is None
    st = w.stats()
    assert st["evidence_states"].get("REJECTED_NON_FACE", 0) >= 1
    assert w.identity.stats()["provisional_created"] == 0


def test_config_f8_lee_os_environ_sobre_env(tmp_path, monkeypatch):
    # Las units systemd activan por Environment= (os.environ) y deben mandar
    # sobre un `.env` que diga 0 (mecanismo de ACTIVATE F8).
    (tmp_path / ".env").write_text(
        "RF_EVIDENCE_STATES_V3=0\nRF_KEEP_LOW_QUALITY=0\n", encoding="utf-8")
    monkeypatch.setenv("RF_EVIDENCE_STATES_V3", "1")
    monkeypatch.setenv("RF_KEEP_LOW_QUALITY", "1")
    monkeypatch.setenv("RF_EVIDENCE_MAX_ALTERNATIVES", "2")
    monkeypatch.setenv("RF_EVIDENCE_RETENTION_S", "12.5")
    cfg = Config.from_env(str(tmp_path))
    assert cfg.evidence_states_v3 is True
    assert cfg.keep_low_quality is True
    assert cfg.evidence_max_alternatives == 2
    assert cfg.evidence_retention_s == 12.5
    # Sin variable de entorno, manda `.env`.
    monkeypatch.delenv("RF_EVIDENCE_STATES_V3", raising=False)
    monkeypatch.delenv("RF_KEEP_LOW_QUALITY", raising=False)
    (tmp_path / ".env").write_text(
        "RF_EVIDENCE_STATES_V3=1\nRF_KEEP_LOW_QUALITY=1\n", encoding="utf-8")
    cfg2 = Config.from_env(str(tmp_path))
    assert cfg2.evidence_states_v3 is True and cfg2.keep_low_quality is True
    monkeypatch.delenv("RF_EVIDENCE_STATES_V3", raising=False)
    monkeypatch.delenv("RF_KEEP_LOW_QUALITY", raising=False)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg3 = Config.from_env(str(tmp_path))
    assert cfg3.evidence_states_v3 is False and cfg3.keep_low_quality is False


def test_sidecar_antiguo_sigue_siendo_interpretable():
    # Sidecar viejo sin evidence_state -> build_sidecar/PHP derivan legado.
    side = build_sidecar({
        "person": None, "verdict": "discard", "reason": "low_det_score",
        "sin_rostro": True, "generation": "g1", "session_key": "1:17:7",
        "camera_id": "17", "local_id": 1, "ts": 1000.0, "face_side": 30,
    })
    assert side["evidence_state"] == "REJECTED_NON_FACE"
    assert side["estado"] == "sin_rostro"
