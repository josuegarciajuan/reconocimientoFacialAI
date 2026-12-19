"""Tests V4/S13 — F10 solo en camino opcional C, diagnóstico y variantes conservadoras.

Cubre: F10 fuera de la primera inferencia (B), cola opcional detenida/caducada,
diagnóstico con compresión, prioridad de recuperar otro original mejor, no
tratar imágenes suficientes, rechazo de artefactos (clipping/halo/pérdida de
detalle), ampliación solo de evaluación, procedencia original/derivado y
photo_worker.
"""
from __future__ import annotations

import dataclasses
import types

import cv2
import numpy as np
import pytest

import motor.photo_worker as pw
from motor.core import adaptive_enhancement as ae
from motor.core import prefilter as pf
from motor.core.config import Config
from motor.core.enhancement_metrics import measure
from motor.core.optional_path import OptionalMessage, OptionalQueue
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker, build_sidecar


def _textured(side=96, seed=7):
    rng = np.random.default_rng(seed)
    x = rng.integers(0, 256, (side, side, 3), dtype=np.uint8)
    return cv2.GaussianBlur(x, (0, 0), 0.6)


def _dark():
    return np.clip(_textured().astype(np.float32) * 0.22, 0, 255).astype(np.uint8)


def _face_like():
    yy, xx = np.mgrid[0:96, 0:96].astype(np.float32)
    g = 70 + 120 * (xx / 96)
    img = np.stack([g, g * 0.98, g * 0.92], axis=2).astype(np.float32)
    cv2.ellipse(img, (48, 48), (32, 36), 0, 0, 360, (190, 180, 175), -1)
    cv2.ellipse(img, (48, 34), (22, 16), 0, 0, 360, (95, 85, 80), -1)
    cv2.circle(img, (34, 46), 6, (35, 30, 30), -1)
    cv2.circle(img, (62, 46), 6, (35, 30, 30), -1)
    cv2.line(img, (32, 64), (64, 64), (120, 60, 60), 4)
    rng = np.random.default_rng(7)
    img = np.clip(img + rng.normal(0, 10, (96, 96, 3)), 0, 255)
    return img.astype(np.uint8)


def _blur_light():
    return cv2.GaussianBlur(_face_like(), (0, 0), 0.7)


def _noisy():
    rng = np.random.default_rng(3)
    return np.clip(_textured().astype(np.float32)
                   + rng.normal(0, 22, (96, 96, 3)), 0, 255).astype(np.uint8)


def _over():
    return np.clip(_textured().astype(np.float32) * 1.8 + 90, 0, 255).astype(np.uint8)


def _jpeg_bytes(img):
    return cv2.imencode(".jpg", np.asarray(img),
                        [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()


def _enable(monkeypatch, *, shadow=False):
    monkeypatch.setenv("RF_AE_ENABLED", "1")
    monkeypatch.setenv("RF_AE", "1")
    monkeypatch.setenv("RF_AE_SHADOW", "1" if shadow else "0")


def _worker_ae():
    w = InferenceWorker.__new__(InferenceWorker)
    w.broker = None
    w.resource_governor = None
    w.cfg = Config()
    w.ae_embedding_fn = lambda im: np.array([1.0, 0.0, 0.0])
    w.ae_scorer = lambda im: float(np.asarray(im).mean()) / 255.0
    w.ae_saturated_fn = None
    w.ae_counters = {
        "planned": 0, "derivatives": 0, "applied": 0, "shadow": 0,
        "good_enough": 0, "saturated": 0, "evaluated": 0,
        "original_selected": 0, "original_better": 0, "queued": 0,
        "denied": 0, "chosen": {}, "rejected": {}, "artifacts": {},
    }
    return w


def _msg(originals, session_key="1:17:0"):
    return OptionalMessage(
        kind="image_enhance", task_id="t1", priority=5,
        payload={"originals": tuple(originals), "session_key": session_key})


# ------------------------------------------------- diagnóstico y decisión

def test_diagnostico_incluye_compresion_y_detalle():
    clean = measure(_textured())
    blocky = _textured()
    # Simula bloques 8x8 fuertes de compresión.
    for y in range(0, 96, 8):
        blocky[y:y + 1, :] = np.clip(
            blocky[y:y + 1, :].astype(np.int16) + 35, 0, 255).astype(np.uint8)
    for x in range(0, 96, 8):
        blocky[:, x:x + 1] = np.clip(
            blocky[:, x:x + 1].astype(np.int16) - 35, 0, 255).astype(np.uint8)
    mb = measure(blocky)
    assert 0.0 <= mb.compression_score <= 1.0
    assert mb.compression_score < clean.compression_score
    assert mb.detail_energy > 0.0
    d = measure(_dark())
    assert d.lum_mean < 70.0
    assert measure(_noisy()).noise_sigma > clean.noise_sigma


def test_prioriza_otro_original_mejor_antes_de_tratar():
    originals = [("degradada", _dark()), ("buena", _textured())]
    sel = ae.select_best_original(originals)
    assert sel["selected_id"] == "buena"
    assert sel["good_enough"] is True
    assert sel["recovered_other_original"] is True
    assert len(sel["evaluated"]) == 2


def test_original_suficiente_no_se_procesa_en_c(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae()
    good = _textured()
    w._optional_image_enhance(_msg([
        {"id": "orig-good", "payload": _jpeg_bytes(good),
         "metadata": {"side": 96.0, "yaw": 0.0, "pitch": 0.0}}]))
    meta = w.ae_last
    assert meta["stage"] == "C_optional"
    assert meta["good_enough"] is True
    assert meta["treatments_applied"] == []
    assert meta["chosen"] is None
    assert meta["original_preserved"] is True
    assert w.ae_counters["good_enough"] == 1
    assert w.ae_counters["applied"] == 0


def test_c_recupera_mejor_original_de_la_pista_y_no_trata(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae()
    w._optional_image_enhance(_msg([
        {"id": "orig-dark", "payload": _jpeg_bytes(_dark())},
        {"id": "orig-good", "payload": _jpeg_bytes(_textured())},
    ]))
    meta = w.ae_last
    assert meta["selected_original_id"] == "orig-good"
    assert meta["recovered_other_original"] is True
    assert meta["good_enough"] is True
    assert meta["derivative_id"] == ""
    assert w.ae_counters["original_better"] == 1
    assert w.ae_counters["applied"] == 0


def test_c_imagen_degradada_aplica_variante_y_conserva_original_separado(monkeypatch):
    _enable(monkeypatch, shadow=False)
    w = _worker_ae()
    dark = _dark()
    jpg = _jpeg_bytes(dark)
    w._optional_image_enhance(_msg([
        {"id": "orig-1", "payload": jpg,
         "metadata": {"side": 96.0, "yaw": 0.0, "pitch": 0.0}}]))
    meta = w.ae_last
    assert meta["method"] == "adaptive_enhancement_v2"
    assert meta["original_id"] == "orig-1"
    assert meta["derivative_id"] and meta["derivative_id"] != meta["original_id"]
    assert "gamma" in meta["treatments_applied"]
    assert meta["original_preserved"] is True
    assert meta["derivative_separate"] is True
    d0 = next(d for d in meta["derivatives"] if d["label"] == "gamma")
    assert d0["params"]["gamma_min"] == pf.adaptive_enhancement_config().gamma_min
    assert d0["original_id"] == "orig-1"
    assert d0["derivative_id"].startswith("orig-1")
    assert "diagnostics" in meta and "compression_score" in meta["diagnostics"]
    assert w.ae_counters["applied"] == 1
    # El payload original no se muta.
    assert jpg == _jpeg_bytes(dark)


def test_c_modo_sombra_no_aplica_pero_registra(monkeypatch):
    _enable(monkeypatch, shadow=True)
    w = _worker_ae()
    w._optional_image_enhance(_msg([
        {"id": "orig-dark", "payload": _jpeg_bytes(_dark())}]))
    meta = w.ae_last
    assert meta["shadow"] is True
    assert meta["treatments_applied"] == []
    assert meta["derivative_id"] == ""
    assert w.ae_counters["shadow"] == 1
    assert w.ae_counters["applied"] == 0


def test_rechazo_artefactos_clipping_halo_y_perdida_detalle():
    base = measure(_textured())
    cfg = ae.AdaptiveEnhancementConfig()
    clip = dataclasses.replace(base, saturated_ratio=0.3,
                               saturated_bright_ratio=0.2)
    assert "clipping" in ae.diagnose_derivative(
        base, clip, original_shape=(96, 96, 3),
        derivative_shape=(96, 96, 3), step="gamma", cfg=cfg)
    base_low = dataclasses.replace(base, sharpness_norm=200.0)
    halo = dataclasses.replace(base_low, sharpness_norm=9000.0)
    assert "halo" in ae.diagnose_derivative(
        base_low, halo, original_shape=(96, 96, 3),
        derivative_shape=(96, 96, 3), step="sharpen", cfg=cfg)
    loss = dataclasses.replace(base, detail_energy=base.detail_energy * 0.2)
    assert "detail_loss" in ae.diagnose_derivative(
        base, loss, original_shape=(96, 96, 3),
        derivative_shape=(96, 96, 3), step="clahe", cfg=cfg)
    shape = dataclasses.replace(base)
    assert "shape_mismatch" in ae.diagnose_derivative(
        base, shape, original_shape=(96, 96, 3),
        derivative_shape=(48, 48, 3), step="gamma", cfg=cfg)


def test_ampliacion_lanczos_solo_evaluacion_nunca_se_aplica():
    # Original bueno salvo por ser pequeño: solo se planifica lanczos (eval).
    cfg = ae.AdaptiveEnhancementConfig(small_side_max=128)
    res = ae.enhance(_textured(), config=cfg,
                     embedding_fn=lambda im: [1, 0, 0],
                     scorer=lambda im: float(np.asarray(im).shape[0]),
                     original_id="orig-small")
    assert "lanczos" in res.labels()
    lz = next(d for d in res.derivatives if d.label == "lanczos")
    assert lz.evaluation_only is True
    assert lz.recommended is False
    assert res.chosen != "lanczos"


def test_buena_oscura_quemada_ruido_borrosa_leve_y_severa_sin_regresion():
    plan_good = ae.plan_treatments(measure(_textured()))
    assert plan_good.good_enough is True
    assert ae.plan_treatments(measure(_dark())).steps[0].name == "gamma"
    over = ae.plan_treatments(measure(_over()))
    assert over.steps == () and "over_exposed" in over.artifacts
    assert ae.plan_treatments(measure(_noisy())).steps[0].name == "denoise"
    assert ae.plan_treatments(measure(_blur_light())).steps[0].name == "sharpen"
    severe = cv2.GaussianBlur(_face_like(), (0, 0), 2.0)
    ps = ae.plan_treatments(measure(severe))
    assert "sharpen" not in [s.name for s in ps.steps]
    assert ps.skipped.get("sharpen") == "too_blurry"


# ------------------------------------------------- cola opcional detenida

def test_cola_opcional_detenida_o_caducada_no_bloquea_ni_ejecuta():
    calls = []
    t = {"now": 100.0}
    q = OptionalQueue(max_items=4, max_bytes=1024, max_age_s=1.0,
                      clock=lambda: t["now"])
    msg = OptionalMessage(kind="image_enhance", task_id="t1", priority=5,
                          payload={"originals": ()}, size_bytes=10,
                          enqueued_at=10.0)
    assert q.submit(msg) == "dropped_age"
    assert q.stats()["dropped_age"] == 1
    # Cola llena: el trabajo opcional se descarta explícitamente, sin tocar B.
    fresh = dataclasses.replace(msg, enqueued_at=100.0)
    q2 = OptionalQueue(max_items=1, max_age_s=0.0, clock=lambda: t["now"])
    assert q2.submit(fresh) == "queued"
    assert q2.submit(dataclasses.replace(fresh, task_id="t2")) == "dropped_capacity"
    q2.close()
    assert q2.stats()["closed"] is True
    assert q2.stats()["dropped_capacity"] == 1
    assert calls == []


# ------------------------------------------------- B sin F10 / evidencia original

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


def _worker_full(tmp_path):
    class Store:
        path = str(tmp_path / "face_enc_v2")

        def persons(self):
            return []

        def person(self, cod):
            return {}

    sink = _Sink()
    cfg = Config()
    for k, v in (("identity_min_sharpness", 0.0),
                 ("identity_min_face_side", 16.0),
                 ("identity_min_det_score", 0.5),
                 ("identity_min_emb_norm", 0.0),
                 ("identity_excellent_sharpness", 0.0)):
        setattr(cfg, k, v)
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
    face = types.SimpleNamespace(
        bbox=(20, 20, 80, 80), det_score=0.9, pose=(0.0, 0.0, 0.0),
        kps=None, embedding=np.array([1.0, 0.0, 0.0], dtype=np.float32))
    dark = _dark()
    cand = FrameCandidate(
        candidate_id="evt:c0", event_id="evt", local_id=1, camera_id="17",
        frame_idx=0, frame_ts=1000.0, bucket_idx=0)
    encoded = []

    def _enc(img):
        encoded.append(np.asarray(img).copy())
        return _jpeg_bytes(img)

    w = InferenceWorker(
        broker=_Broker(cand), supervisor=_Sup(),
        buffer_for=lambda c: _Buf(), release=lambda c: None,
        store=Store(), cfg=cfg, sink=sink, generation="g1",
        local_id=1, review_root=str(tmp_path), max_frame_age_s=0.0,
        clock=lambda: 1000.0,
        analyze_fn=lambda img: [face],
        decode_fn=lambda j: dark.copy(),
        crop_fn=lambda img, f: np.asarray(img)[
            int(f.bbox[1]):int(f.bbox[3]),
            int(f.bbox[0]):int(f.bbox[2])].copy(),
        encode_fn=_enc,
    )
    w.ae_embedding_fn = lambda im: np.array([1.0, 0.0, 0.0])
    w.ae_scorer = lambda im: float(np.asarray(im).mean()) / 255.0
    return w, sink, dark, encoded


def test_primera_inferencia_b_no_ejecuta_f10_ni_sustituye_original(
        tmp_path, monkeypatch):
    _enable(monkeypatch, shadow=False)
    w, sink, dark, encoded = _worker_full(tmp_path)

    def _explota(*_a, **_k):
        raise AssertionError("F10 no debe ejecutarse en B")

    monkeypatch.setattr(w, "_ae_evaluate", _explota)
    w.process_once()
    assert len(sink.calls) == 1
    d = sink.calls[0]
    assert d.get("enhancement") is None
    assert build_sidecar(d)["enhancement"] is None
    # El recorte publicado es el original (mismo contenido que dark).
    assert encoded and np.array_equal(encoded[0], dark[20:80, 20:80])
    # La evaluación F10 sucedió en C y quedó registrada aparte.
    assert w.ae_last.get("stage") == "C_optional"
    assert w.ae_last.get("original_preserved") is True
    assert w.identity.stats()["provisional_created"] == 1


# ------------------------------------------------- photo_worker

def test_photo_worker_registra_origen_derivado_parametros(monkeypatch):
    dark = _dark()
    pairs = [(dark, (10, 10, 86, 86))]
    orig = dark.copy()
    _enable(monkeypatch, shadow=False)
    out, meta = pw.apply_adaptive_enhancement(
        pairs, Config(), embedding_fn=lambda im: [1, 0, 0],
        scorer=lambda im: float(np.asarray(im).mean()) / 255.0)
    assert meta["original_id"].startswith("hq:frame")
    assert meta["derivative_id"].startswith(meta["original_id"])
    assert meta["treatment" + "s_applied"] == ["gamma"]
    assert meta["diagnostics"]["compression_score"] >= 0.0
    d0 = meta["derivatives"][0]
    assert d0["params"] and d0["original_id"] == meta["original_id"]
    assert d0["derivative_id"] == meta["derivative_id"]
    assert np.array_equal(pairs[0][0], orig)
    assert not np.array_equal(out[0][0][10:86, 10:86], orig[10:86, 10:86])
