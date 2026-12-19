"""Tests V3/F10 — integración de la restauración adaptativa (F10L) tras flags.

Cubre: flags OFF/sombra/activo, imágenes oscuras/sobreexpuestas/con ruido/
borrosas/buena calidad, artefactos (sobreenfoque), límite de 2 variantes y
saturación F2, verificación de identidad por embedding inyectado + scorer
original vs derivado, original siempre preservado, sidecar con tratamientos/
frames/método/motivo, photo_worker y aprendizaje sobre banco reservado.
"""
from __future__ import annotations

import types

import cv2
import numpy as np
import pytest

import motor.photo_worker as pw
from motor.core import adaptive_enhancement as ae
from motor.core import prefilter as pf
from motor.core.config import Config
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import (
    InferenceWorker, build_sidecar)


# ------------------------------------------------------------------ helpers

def _dark(seed=1):
    rng = np.random.default_rng(seed)
    return np.clip(rng.random((120, 120, 3)) * 30 + 15, 0, 255).astype(np.uint8)


def _noisy(seed=2):
    rng = np.random.default_rng(seed)
    return rng.integers(40, 200, (120, 120, 3), dtype=np.uint8)


def _blurry(seed=3):
    h, w = 120, 120
    yy, xx = np.mgrid[0:h, 0:w]
    base = (125 + 40 * np.sin(xx / 2.0) * np.cos(yy / 2.4)
            + 20 * np.sin(xx / 4.0))
    img = np.dstack([base, base, base]).clip(0, 255).astype(np.uint8)
    return img


def _good(seed=4):
    rng = np.random.default_rng(seed)
    x = rng.integers(0, 256, (120, 120, 3), dtype=np.uint8)
    return cv2.GaussianBlur(x, (0, 0), 0.6)


def _over(seed=5):
    return np.full((120, 120, 3), 250, dtype=np.uint8)


def _over_sharp(seed=6):
    img = np.zeros((120, 120, 3), dtype=np.uint8)
    img[::2, ::2] = 255
    img[1::2, 1::2] = 255
    return img


def _face(bbox=(20, 20, 80, 80), det=0.9, yaw=0.0, pitch=0.0, kps=None):
    return types.SimpleNamespace(
        bbox=tuple(bbox), det_score=float(det), pose=(yaw, pitch, 0.0),
        kps=kps, embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))


def _obs(side=60.0, yaw=0.0, pitch=0.0, det=0.9):
    return types.SimpleNamespace(
        face_side=float(side), yaw=float(yaw), pitch=float(pitch),
        det_score=float(det), key="o:0", ts=1000.0, camera_id="17",
        sharpness=80.0, sharpness_norm=80.0)


def _worker_ae(**kw):
    w = InferenceWorker.__new__(InferenceWorker)
    w.broker = None
    w.resource_governor = None
    w.ae_embedding_fn = kw.get("embedding_fn")
    w.ae_scorer = kw.get("scorer")
    w.ae_saturated_fn = kw.get("saturated_fn")
    w.ae_counters = {
        "planned": 0, "derivatives": 0, "applied": 0,
        "shadow": 0, "good_enough": 0, "saturated": 0,
        "chosen": {}, "rejected": {}, "artifacts": {},
    }
    return w


def _enable(monkeypatch, *, shadow=True, **kw):
    monkeypatch.setenv("RF_AE_ENABLED", "1")
    monkeypatch.setenv("RF_AE_SHADOW", "1" if shadow else "0")
    for k, v in kw.items():
        monkeypatch.setenv(k, str(v))


def _disable(monkeypatch):
    for k in ("RF_AE_ENABLED", "RF_AE", "RF_AE_SHADOW"):
        monkeypatch.delenv(k, raising=False)


# --------------------------------------------------------------- flags/config

def test_flags_default_off_sombra_segura_y_configurable(monkeypatch):
    _disable(monkeypatch)
    assert pf.adaptive_enhancement_enabled() is False
    assert pf.adaptive_enhancement_shadow() is True
    assert pf.adaptive_enhancement_apply() is False
    _enable(monkeypatch, shadow=True)
    assert pf.adaptive_enhancement_enabled() is True
    assert pf.adaptive_enhancement_shadow() is True
    assert pf.adaptive_enhancement_apply() is False
    _enable(monkeypatch, shadow=False, RF_AE_MAX_VARIANTS="9",
            RF_AE_IDENTITY_MIN_COS="0.93", RF_AE_SHARPEN="0")
    assert pf.adaptive_enhancement_apply() is True
    cfg = pf.adaptive_enhancement_config()
    assert cfg.max_variants == 2          # tope duro ≤2
    assert cfg.identity_min_cos == pytest.approx(0.93)
    assert cfg.sharpen_enabled is False
    # Alias RF_AE también activa.
    _disable(monkeypatch)
    monkeypatch.setenv("RF_AE", "1")
    assert pf.adaptive_enhancement_enabled() is True


def test_flag_off_no_invoca_libreria(monkeypatch):
    _disable(monkeypatch)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: 1.0)
    img = _dark()
    before = img.copy()
    meta, applied = w._ae_evaluate(img, _face(), (20, 20, 80, 80), _obs())
    assert meta is None and applied is None
    assert np.array_equal(img, before)
    pairs = [(img, (20, 20, 80, 80))]
    out, m = pw.apply_adaptive_enhancement(pairs, Config())
    assert m is None and out is pairs


# ---------------------------------------------- 1) escenas y artefactos

def test_dark_image_plan_gamma_y_aplicacion_activa(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(
        embedding_fn=lambda im: np.array([1.0, 0, 0]),
        scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    img = _dark()
    orig = img.copy()
    meta, applied = w._ae_evaluate(img, _face(), (20, 20, 80, 80), _obs())
    assert meta is not None
    assert "gamma" in meta["planned"]
    assert meta["method"] == "adaptive_enhancement_v1"
    assert meta["frames_considered"] == 1
    assert meta["original_preserved"] is True
    assert meta["identity_used_original"] is True
    assert meta["chosen"] == "gamma"
    assert meta["treatments_applied"] == ["gamma"]
    assert applied is not None and applied.shape == img.shape
    # El original nunca se muta.
    assert np.array_equal(img, orig)
    d0 = next(d for d in meta["derivatives"] if d["label"] == "gamma")
    assert d0["identity_compatible"] is True
    assert d0["identity_cos"] >= 0.90
    assert d0["score_derivative"] > d0["score_original"]
    assert d0["reason"] == "recommended"


def test_imagen_ya_suficiente_no_se_procesa(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: 1.0)
    meta, applied = w._ae_evaluate(_good(), _face(), (20, 20, 80, 80), _obs())
    assert meta["good_enough"] is True
    assert meta["planned"] == [] and meta["derivatives"] == []
    assert meta["chosen"] is None and meta["treatments_applied"] == []
    assert applied is None
    assert w.ae_counters["good_enough"] == 1


def test_sobreexpuesta_no_procesa_y_marca_artefactos(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, applied = w._ae_evaluate(_over(), _face(), (20, 20, 80, 80), _obs())
    assert "over_exposed" in meta["artifacts"]
    assert meta["planned"] == [] and meta["derivatives"] == []
    assert meta["chosen"] is None and applied is None
    assert w.ae_counters["artifacts"].get("over_exposed", 0) >= 1


def test_ruido_plan_denoise(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, _ = w._ae_evaluate(_noisy(), _face(), (20, 20, 80, 80), _obs())
    assert "denoise" in meta["planned"]
    assert "sharpen" not in meta["planned"]


def test_ligeramente_borrosa_plan_sharpen(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, _ = w._ae_evaluate(_blurry(), _face(), (20, 20, 80, 80), _obs())
    assert "sharpen" in meta["planned"]


def test_sobreenfoque_detectado_y_sharpen_omitido(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: 1.0)
    meta, _ = w._ae_evaluate(_over_sharp(), _face(), (20, 20, 80, 80), _obs())
    assert "over_sharpened" in meta["artifacts"]
    assert meta["skipped"].get("sharpen") == "over_sharpened"
    assert "sharpen" not in meta["planned"]
    assert w.ae_counters["artifacts"].get("over_sharpened", 0) >= 1


def test_max_dos_variantes_y_saturacion_f2(monkeypatch):
    _enable(monkeypatch, shadow=False)
    # Imagen oscura dispara gamma+clahe (2 variantes normales).
    img = _dark(seed=9)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, _ = w._ae_evaluate(img, _face(), (20, 20, 80, 80), _obs())
    assert len(meta["planned"]) == 2
    assert len(meta["derivatives"]) <= 2
    assert meta["saturated"] is False
    # Saturación inyectada: solo variante primaria (secundarias skipped).
    w2 = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                    scorer=lambda im: float(np.asarray(im).mean()) / 255.0,
                    saturated_fn=lambda: True)
    meta2, _ = w2._ae_evaluate(img, _face(), (20, 20, 80, 80), _obs())
    assert meta2["saturated"] is True
    assert len(meta2["planned"]) == 1
    assert meta2["planned"] == ["gamma"]
    assert meta2["skipped"].get("clahe") == "saturated"
    assert w2.ae_counters["saturated"] == 1


# ------------------------------- 2) compatibilidad embedding/scorer

def test_derivado_incompatible_no_se_recomienda_ni_aplica(monkeypatch):
    _enable(monkeypatch, shadow=False)
    orig = _dark()

    def emb(im):
        # original -> [1,0,0]; cualquier derivado -> [0,1,0] (coseno 0)
        return (np.array([1.0, 0, 0]) if np.array_equal(im, orig)
                else np.array([0.0, 1.0, 0.0]))

    w = _worker_ae(embedding_fn=emb,
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, applied = w._ae_evaluate(orig, _face(), (20, 20, 80, 80), _obs())
    assert meta["chosen"] is None
    assert meta["treatments_applied"] == [] and applied is None
    assert any(d["reason"] == "identity_incompatible"
               for d in meta["derivatives"])
    assert all(d["recommended"] is False for d in meta["derivatives"])


def test_derivado_que_empeora_scorer_no_se_recomienda(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(
        embedding_fn=lambda im: [1, 0, 0],
        scorer=lambda im: 1.0 if float(np.asarray(im).mean()) < 60 else 0.0)
    meta, applied = w._ae_evaluate(_dark(), _face(), (20, 20, 80, 80), _obs())
    assert meta["chosen"] is None and applied is None
    assert any(d["reason"] == "no_improvement"
               for d in meta["derivatives"])


def test_sin_embedding_no_recomienda_derivado(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae(embedding_fn=None,
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, applied = w._ae_evaluate(_dark(), _face(), (20, 20, 80, 80), _obs())
    assert meta["chosen"] is None and applied is None
    assert all(d["recommended"] is False for d in meta["derivatives"])


def test_modo_sombra_registra_chosen_sin_aplicar(monkeypatch):
    _enable(monkeypatch, shadow=True)
    w = _worker_ae(embedding_fn=lambda im: [1, 0, 0],
                   scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    meta, applied = w._ae_evaluate(_dark(), _face(), (20, 20, 80, 80), _obs())
    assert meta["shadow"] is True
    assert meta["chosen"] == "gamma"
    assert meta["treatments_applied"] == []
    assert applied is None
    assert w.ae_counters["shadow"] == 1


# ----------------------------- 3) worker + sidecar (original conservado)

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
    def __init__(self, cand):
        self.cand = cand

    def pop_with_meta(self):
        c, self.cand = self.cand, None
        return c, 0.0

    def pending(self):
        return 0

    def stats(self):
        return {"saturated": False}


class _Buf:
    jpeg = b"dark"


def _worker_f10(tmp_path):
    class Store:
        path = str(tmp_path / "face_enc_v2")

        def persons(self):
            return []

        def person(self, cod):
            return {}

    sink = _Sink()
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
    cfg.rescue_enabled = False
    cfg.stream_hq_enabled = False
    cfg.object_registry_suppress = False
    cfg.apariencia_enabled = False
    cfg.busto_enabled = False
    cfg.facezone_enabled = False
    cfg.body_redetect_enabled = False
    cfg.stream_publish_sin_rostro = True
    cfg.stream_publish_presencia_sin_cara = True

    face = _face(bbox=(20, 20, 80, 80))
    dark = _dark()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=1000.0, bucket_idx=0)
    w = InferenceWorker(
        broker=_Broker(cand), supervisor=_Sup(),
        buffer_for=lambda c: _Buf(), release=lambda c: None,
        store=Store(), cfg=cfg, sink=sink, generation="g1",
        local_id=1, review_root=str(tmp_path), max_frame_age_s=0.0,
        clock=lambda: 1000.0,
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: dark.copy(),
        crop_fn=lambda img, f: np.asarray(img)[
            int(f.bbox[1]):int(f.bbox[3]), int(f.bbox[0]):int(f.bbox[2])].copy(),
        encode_fn=lambda img: cv2.imencode(
            ".jpg", np.asarray(img), [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes(),
    )
    w.ae_embedding_fn = lambda im: np.array([1.0, 0.0, 0.0])
    w.ae_scorer = lambda im: float(np.asarray(im).mean()) / 255.0
    return w, sink


def test_worker_no_mejora_en_primera_inferencia_y_registra_en_c(tmp_path, monkeypatch):
    # V4/S13: la publicación de B conserva el original sin enhancement;
    # el diagnóstico/mejora se ejecuta exclusivamente en C (aquí inline en
    # tests sin hilo opcional) y registra ids/parámetros separados.
    _enable(monkeypatch, shadow=False)
    w, sink = _worker_f10(tmp_path)
    w.process_once()
    assert len(sink.calls) == 1
    d = sink.calls[0]
    assert d.get("enhancement") is None
    side = build_sidecar(d)
    assert side["enhancement"] is None
    # La decisión de identidad usó la observación original: sigue creando su
    # identidad provisional sin que el derivado altere la identidad.
    assert w.identity.stats()["provisional_created"] == 1
    meta = w.ae_last
    assert meta.get("method") == "adaptive_enhancement_v2"
    assert meta.get("stage") == "C_optional"
    assert meta.get("original_preserved") is True
    assert meta.get("original_id")
    assert meta.get("derivatives")
    assert any(x["label"] == "gamma" and x["params"]
               for x in meta.get("derivatives", []))
    assert w.ae_counters["evaluated"] >= 1
    assert w.ae_counters["applied"] == 1
    assert meta["derivative_id"] and meta["derivative_id"].startswith(
        meta["original_id"])


def test_sidecar_antiguo_sin_enhancement_es_compatible():
    side = build_sidecar({
        "person": "AbC123", "verdict": "match", "generation": "g1",
        "session_key": "1:17:7", "camera_id": "17", "local_id": 1,
        "ts": 1000.0,
    })
    assert side.get("enhancement") is None
    assert side["estado"] == "asignado" and side["person"] == "AbC123"


# ------------------------------------- 4) photo_worker y banco reservado

def test_photo_worker_apply_shadow_active_y_saturation(monkeypatch):
    dark = _dark()
    pairs = [(dark, (20, 20, 80, 80))]
    orig = dark.copy()
    _disable(monkeypatch)
    out, meta = pw.apply_adaptive_enhancement(pairs, Config())
    assert meta is None and out is pairs
    _enable(monkeypatch, shadow=True)
    out, meta = pw.apply_adaptive_enhancement(
        pairs, Config(), embedding_fn=lambda im: [1, 0, 0],
        scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    assert meta["shadow"] is True and meta["treatments_applied"] == []
    assert np.array_equal(out[0][0], orig)
    _enable(monkeypatch, shadow=False)
    out, meta = pw.apply_adaptive_enhancement(
        pairs, Config(), embedding_fn=lambda im: [1, 0, 0],
        scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    assert meta["treatments_applied"] == ["gamma"]
    assert not np.array_equal(out[0][0][20:80, 20:80], orig[20:80, 20:80])
    # El original no se muta y se conserva en la lista de entrada.
    assert np.array_equal(pairs[0][0], orig)
    # Saturación: solo una variante primaria.
    out_s, meta_s = pw.apply_adaptive_enhancement(
        pairs, Config(), shadow=False, saturated=True,
        embedding_fn=lambda im: [1, 0, 0],
        scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    assert meta_s["saturated"] is True
    assert len(meta_s["planned"]) == 1


def test_learning_disables_treatment_that_worsens_on_holdout():
    samples = [_dark(seed=i) for i in range(8)]
    # Scorer que prefiere imágenes más oscuras: gamma (aclara) empeora.
    scorer = lambda im: -float(np.asarray(im).mean())
    cfg0 = ae.AdaptiveEnhancementConfig()
    cfg1, report = ae.learn_enabled_treatments(
        samples, scorer, config=cfg0, holdout_fraction=0.34, min_samples=6)
    assert report["treatments"]["gamma"]["kept"] is False
    assert cfg1.gamma_enabled is False
    # Un tratamiento que no empeora se mantiene (p. ej. clahe con datos nulos
    # o delta positivo); al menos el reporte es consistente.
    for name, info in report["treatments"].items():
        assert info["kept"] == (info.get("mean_delta", 0) > 0 or
                                info.get("reason") == "sin_datos")
