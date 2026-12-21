"""Tests V3/F9 — selección de la mejor fotografía del recorrido.

Cubre: puntuación combinada 0-1 con pesos configurables, resolución real vs
interpolación, no preferir cara grande deteriorada, reserva de 4 candidatas
diversas (global/resolución/frontalidad/nitidez), conservación ante invalidación,
deduplicación por imagen casi idéntica, cierre/liberación de memoria, no mezclar
personas, y herramienta de evaluación manual ciega (sin inventar resultados).
"""
from __future__ import annotations

import json
import types

import cv2
import numpy as np
import pytest

from motor.core.config import Config
from motor.core.frame_quality import BestPhotoReserve
from motor.core.quality import (
    BestPhotoWeights, PhotoFeatures, best_photo_enabled,
    compression_artifact_score, face_frontality_feature,
    face_resolution_feature, illumination_feature, score_face_photo,
    score_photo_features, visibility_feature)
from motor.core.quality_reference import (
    BLIND_EVAL_PROTOCOL, split_tuning_validation, tally_blind_eval,
    write_blind_eval_manifest, write_blind_eval_protocol)
from motor.stream_inference_worker import InferenceWorker
import motor.photo_worker as pw


# ------------------------------------------------------------------ helpers

def _feat(**kw):
    base = dict(native_side_px=80.0, sharpness_norm=90.0, yaw=2.0,
                pitch=1.0, det_score=0.9, mean_lum=125.0, visibility=1.0,
                compression=1.0, upscale_factor=1.0)
    base.update(kw)
    return PhotoFeatures(**base)


def _fp(n: int) -> str:
    import hashlib
    digest = hashlib.sha256(f"fp-{int(n)}".encode()).digest()
    return "".join(f"{b:08b}" for b in digest)[:64]


def _textured(side=120, seed=1):
    rng = np.random.default_rng(seed)
    base = rng.integers(30, 230, (side, side, 3), dtype=np.uint8)
    # Detalle fino para que el Laplaciano sea alto.
    base[::4, ::4] = 255
    base[1::4, 1::4] = 10
    return base


def _face_box(bbox, det=0.9, yaw=0.0, pitch=0.0, kps=None):
    return types.SimpleNamespace(
        bbox=tuple(bbox), det_score=float(det), pose=(yaw, pitch, 0.0),
        kps=kps)


def _worker_f9(monkeypatch=None):
    w = InferenceWorker.__new__(InferenceWorker)
    w._best_photo_pools = {}
    w._best_photo_weights = None
    w._best_photo_last = {}
    for c in ("best_photo_offered", "best_photo_selected",
              "best_photo_alternatives", "best_photo_invalid_kept",
              "best_photo_released_bytes"):
        setattr(w, c, 0)
    w.crop = lambda img, face: np.asarray(img).copy()
    w._hq_media_pending = {}
    w._hq_frames = {}
    w._evidence_policy = None
    w.identity = types.SimpleNamespace(close=lambda key: None)
    w.local_id = 1
    w._tracks = {}
    w._next_tid = 0
    w.cfg = Config()
    return w


# ----------------------------------------------------------- 9.2 puntuación

def test_flag_y_pesos_configurables_por_entorno(monkeypatch):
    monkeypatch.delenv("RF_BEST_PHOTO_V3", raising=False)
    monkeypatch.delenv("RF_BEST_PHOTO_W_RES", raising=False)
    assert best_photo_enabled() is False
    w = BestPhotoWeights()
    assert w.native_resolution == 25 and w.sharpness == 25
    assert w.frontality == 15 and w.detection == 10
    assert w.illumination == 10 and w.visibility == 10
    assert w.compression == 5
    norm = w.normalized()
    assert sum(norm.as_dict().values()) == pytest.approx(1.0)
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")
    monkeypatch.setenv("RF_BEST_PHOTO_W_SHARP", "40")
    monkeypatch.setenv("RF_BEST_PHOTO_W_RES", "10")
    assert best_photo_enabled() is True
    w2 = BestPhotoWeights.desde_entorno()
    assert w2.sharpness == 40 and w2.native_resolution == 10
    # Suma 0 -> vuelve a defaults seguros.
    bad = BestPhotoWeights(0, 0, 0, 0, 0, 0, 0).normalized()
    assert sum(bad.as_dict().values()) == pytest.approx(1.0)
    assert bad.native_resolution == pytest.approx(0.25)


def test_imagen_nitida_mejor_que_borrosa_equivalente():
    sharp = _textured(seed=3)
    blur = cv2.GaussianBlur(sharp, (15, 15), 4.0)
    face = _face_box((10, 10, 110, 110))
    s_sharp = score_face_photo(sharp, face, native_side_px=100,
                               upscale_factor=1.0)
    s_blur = score_face_photo(blur, face, native_side_px=100,
                              upscale_factor=1.0)
    assert 0.0 <= s_sharp.score <= 1.0
    assert s_sharp.score > s_blur.score
    # Con las mismas features salvo nitidez, la nítida gana.
    w = BestPhotoWeights()
    a = score_photo_features(_feat(sharpness_norm=110), weights=w)
    b = score_photo_features(_feat(sharpness_norm=15), weights=w)
    assert a.score > b.score


def test_resolucion_real_mejor_que_interpolacion():
    w = BestPhotoWeights()
    real = score_photo_features(
        _feat(native_side_px=120, upscale_factor=1.0), weights=w)
    interp = score_photo_features(
        _feat(native_side_px=120, upscale_factor=2.0), weights=w)
    nativo60 = score_photo_features(
        _feat(native_side_px=60, upscale_factor=1.0), weights=w)
    assert real.score > interp.score
    assert interp.score == pytest.approx(nativo60.score)
    assert face_resolution_feature(120, upscale_factor=1.0) > \
        face_resolution_feature(120, upscale_factor=2.0)


def test_no_prefiere_cara_grande_deteriorada():
    w = BestPhotoWeights()
    grande_mala = score_photo_features(_feat(
        native_side_px=140, sharpness_norm=8, yaw=55, pitch=25,
        det_score=0.55, mean_lum=25, visibility=0.25, compression=0.1),
        weights=w)
    pequena_buena = score_photo_features(_feat(
        native_side_px=60, sharpness_norm=105, yaw=4, pitch=2,
        det_score=0.95, mean_lum=125, visibility=1.0, compression=1.0),
        weights=w)
    assert pequena_buena.score > grande_mala.score
    # La frontalidad, luz, visibilidad y compresión afectan al score.
    assert face_frontality_feature(0, 0) == pytest.approx(1.0)
    assert face_frontality_feature(80, 0) < 0.2
    assert illumination_feature(125) == pytest.approx(1.0)
    assert illumination_feature(5) < 0.1
    assert visibility_feature(explicit=0.3) == pytest.approx(0.3)
    assert visibility_feature(occlusion_ratio=0.7) == pytest.approx(0.3)
    kps = np.array([[20, 20], [80, 20], [50, 50], [30, 80], [70, 80]],
                   dtype=np.float32)
    assert visibility_feature(_face_box((10, 10, 110, 110), kps=kps)) == \
        pytest.approx(1.0)


def test_artefactos_de_compresion_penalizan():
    rng = np.random.default_rng(5)
    limpia = rng.integers(40, 220, (64, 64, 3), dtype=np.uint8)
    # Imagen "bloqueada": cada bloque 8×8 es uniforme (fronteras muy marcadas).
    bloques = rng.integers(30, 230, (8, 8, 3), dtype=np.uint8)
    blocky = np.repeat(np.repeat(bloques, 8, axis=0), 8, axis=1)
    s_limpia = compression_artifact_score(limpia)
    s_bloque = compression_artifact_score(blocky)
    assert 0.0 <= s_bloque <= 1.0 and 0.0 <= s_limpia <= 1.0
    assert s_limpia > s_bloque


# ----------------------------------------------------- 9.3 reserva diversa

def test_reserva_cuatro_roles_diversos_y_no_duplica_identicas():
    pool = BestPhotoReserve()
    # Inválida inicial no crea reserva.
    assert pool.offer("bad0", payload=None, global_score=1.0) is False
    assert len(pool) == 0 and pool.invalid_dropped == 1
    # 4 candidatas, cada una gana un rol distinto.
    assert pool.offer("glob", b"g" * 100, fingerprint=_fp(1),
                      global_score=0.80, native_side_px=60,
                      frontality=0.90, sharpness_norm=80)
    assert pool.offer("res", b"r" * 100, fingerprint=_fp(2),
                      global_score=0.60, native_side_px=120,
                      frontality=0.70, sharpness_norm=60)
    assert pool.offer("front", b"f" * 100, fingerprint=_fp(3),
                      global_score=0.50, native_side_px=50,
                      frontality=1.00, sharpness_norm=50)
    assert pool.offer("sharp", b"s" * 100, fingerprint=_fp(4),
                      global_score=0.55, native_side_px=55,
                      frontality=0.60, sharpness_norm=120)
    ids = {c.candidate_id for c in pool}
    assert ids == {"glob", "res", "front", "sharp"}
    assert len(pool) == 4
    # Una quinta diversa que no gana ningún rol no entra (tope 4).
    assert pool.offer("peor", b"x" * 100, fingerprint=_fp(5),
                      global_score=0.10, native_side_px=20,
                      frontality=0.10, sharpness_norm=10) is False
    assert {c.candidate_id for c in pool} == ids
    # Una imagen casi idéntica a "res" no crea una quinta entrada.
    assert pool.offer("casi_res", b"q" * 100, fingerprint=_fp(2),
                      global_score=0.40, native_side_px=130,
                      frontality=0.8, sharpness_norm=70) is False
    assert len(pool) == 4


def test_reserva_conserva_mejor_anterior_si_nueva_es_invalida():
    pool = BestPhotoReserve()
    pool.offer("buena", b"a" * 200, fingerprint=_fp(10),
               global_score=0.82, native_side_px=90, frontality=0.95,
               sharpness_norm=100)
    snap_ids = [c.candidate_id for c in pool]
    # Nueva candidata con score alto pero inválida/sin payload: NO sustituye.
    assert pool.offer("invalida", payload=None, valid=True,
                      global_score=0.99, native_side_px=200,
                      fingerprint=_fp(11)) is False
    assert [c.candidate_id for c in pool] == snap_ids
    assert pool.invalid_kept >= 1
    assert pool.select().best_original.candidate_id == "buena"
    # Nueva válida peor: tampoco sustituye.
    assert pool.offer("peor", b"b" * 200, fingerprint=_fp(12),
                      global_score=0.4, native_side_px=50,
                      frontality=0.5, sharpness_norm=40) is False
    assert pool.select().best_original.candidate_id == "buena"


def test_reserva_cierre_elige_original_derivado_y_libera_memoria():
    pool = BestPhotoReserve()
    pool.offer("orig", b"o" * 500, fingerprint=_fp(20),
               global_score=0.80, native_side_px=100,
               frontality=0.9, sharpness_norm=100)
    pool.offer("der", b"d" * 300, fingerprint=_fp(21), derived=True,
               global_score=0.95, native_side_px=120,
               frontality=1.0, sharpness_norm=110)
    assert pool.memory_bytes() == 800
    res = pool.select()
    assert res.best_original.candidate_id == "orig"
    assert res.derived.candidate_id == "der"
    assert res.best_photo.candidate_id == "orig"  # se elige la original
    closed = pool.close()
    assert closed.best_original.candidate_id == "orig"
    assert len(pool) == 0
    assert pool.memory_bytes() == 0
    assert pool.stats()["closed"] is True
    # Tras cerrar no acepta más.
    assert pool.offer("tarde", b"z", fingerprint=_fp(22),
                      global_score=0.99) is False
    # clear() también libera memoria.
    p2 = BestPhotoReserve()
    p2.offer("x", b"x" * 100, fingerprint=_fp(23), global_score=0.5)
    assert p2.memory_bytes() == 100
    p2.clear()
    assert p2.memory_bytes() == 0 and len(p2) == 0


def test_no_mezcla_personas_y_cierre_por_pista_en_worker(monkeypatch):
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")
    w = _worker_f9()
    img = _textured(seed=4)
    face = _face_box((10, 10, 110, 110))
    obs_a = types.SimpleNamespace(
        key="a:0", face_side=100.0, sharpness_norm=100.0, sharpness=100.0,
        ts=1000.0, camera_id="17")
    obs_b = types.SimpleNamespace(
        key="b:0", face_side=45.0, sharpness_norm=30.0, sharpness=30.0,
        ts=1000.0, camera_id="17")
    # Pista A: dos candidatas; pista B: una (otra persona, otra reserva).
    w._offer_best_photo("1:17:1", img, face, face.bbox, obs_a)
    w._offer_best_photo("1:17:1", img, face, face.bbox, obs_b)
    w._offer_best_photo("1:17:2", img, face, face.bbox, obs_b)
    assert len(w._best_photo_pools) == 2
    ids_a = {c.metadata["camera_id"] for c in
             w._best_photo_pools["1:17:1"].candidates()}
    assert ids_a == {"17"}
    assert all(c.metadata["effective_native_side_px"] <= 100.0
               for c in w._best_photo_pools["1:17:1"].candidates())
    # Pista cerrada -> elige mejor, libera pool y memoria.
    w._finalize_best_photo_track("1:17:1")
    assert "1:17:1" not in w._best_photo_pools
    assert w.best_photo_selected == 1
    assert w.best_photo_released_bytes > 0
    assert "1:17:2" in w._best_photo_pools
    w._finalize_best_photo_track("1:17:2")
    assert w._best_photo_pools == {}
    # Sin flag: no crea reservas.
    monkeypatch.delenv("RF_BEST_PHOTO_V3", raising=False)
    w2 = _worker_f9()
    w2._offer_best_photo("1:17:1", img, face, face.bbox, obs_a)
    assert w2._best_photo_pools == {}


def test_track_perdido_interrumpido_cierra_reserva(monkeypatch):
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")
    w = _worker_f9()
    img = _textured(seed=6)
    face = _face_box((10, 10, 100, 100))
    obs = types.SimpleNamespace(
        key="a:0", face_side=90.0, sharpness_norm=90.0, sharpness=90.0,
        ts=1000.0, camera_id="17")
    tid = w._track_for("17", face.bbox, 0, 1000.0)
    clave = f"1:17:{tid}"
    w._offer_best_photo(clave, img, face, face.bbox, obs)
    assert clave in w._best_photo_pools
    # Saltar muchos frames hace caducar la pista; _track_for la cierra y
    # finaliza su reserva aunque el seguimiento se interrumpa.
    w._track_for("17", (500, 500, 560, 560), 999, 2000.0)
    assert clave not in w._best_photo_pools
    assert w.best_photo_selected == 1
    assert w._best_photo_last.get("session_key") == clave


# -------------------------------------------- 9.4/photo_worker y evaluación ciega

def test_photo_worker_elige_mejor_frame_original(monkeypatch):
    sharp = _textured(side=120, seed=8)
    blur = cv2.GaussianBlur(sharp, (15, 15), 4.0)
    pairs = [(blur, (10, 10, 110, 110)), (sharp, (10, 10, 110, 110))]
    monkeypatch.delenv("RF_BEST_PHOTO_V3", raising=False)
    assert pw.select_best_pair_index(pairs) == 0
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")
    assert pw.select_best_pair_index(pairs) == 1


def test_herramienta_evaluacion_ciega_y_split_tuning_validacion(tmp_path):
    paths = []
    for i in range(6):
        a = tmp_path / f"orig_{i}.jpg"
        b = tmp_path / f"new_{i}.jpg"
        a.write_bytes(b"o")
        b.write_bytes(b"n")
        paths.append({"case_id": f"caso{i}", "original": str(a),
                      "new": str(b)})
    manifest_path = tmp_path / "manifest.json"
    key_path = tmp_path / "key.json"
    res = write_blind_eval_manifest(paths, str(manifest_path),
                                    str(key_path), seed=42,
                                    require_existing=True)
    assert res["n"] == 6
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    key = json.loads(key_path.read_text(encoding="utf-8"))
    assert len(manifest) == 6 and len(key) == 6
    # El manifiesto no revela qué lado es original/nuevo.
    for row in manifest:
        assert "original" not in row and "new" not in row
        assert row["A"] and row["B"] and row["respuesta"] is None
        assert set(row["opciones"]) == {"A_mejor", "B_mejor", "empate",
                                        "ambas_invalidas"}
    # Determinismo con la misma semilla.
    m2, k2 = tmp_path / "m2.json", tmp_path / "k2.json"
    write_blind_eval_manifest(paths, str(m2), str(k2), seed=42)
    assert json.loads(manifest_path.read_text()) == json.loads(m2.read_text())
    # Tabulación con respuestas ficticias de prueba (no evaluación humana real).
    for row in manifest[:2]:
        row["respuesta"] = "A_mejor"
    for row in manifest[2:4]:
        row["respuesta"] = "B_mejor"
    manifest[4]["respuesta"] = "empate"
    manifest[5]["respuesta"] = "ambas_invalidas"
    tally = tally_blind_eval(manifest, key)
    assert tally["n"] == 6 and tally["respondidos"] == 6
    assert tally["original_mejor"] + tally["nuevo_mejor"] == 4
    assert tally["empate"] == 1 and tally["ambas_invalidas"] == 1
    proto = tmp_path / "PROTOCOLO.md"
    write_blind_eval_protocol(str(proto))
    assert "evaluación manual ciega" in proto.read_text(encoding="utf-8").lower()
    assert "validación" in BLIND_EVAL_PROTOCOL.lower()
    # Separación ajuste/validación determinista y sin solape.
    cases = [{"id": i} for i in range(20)]
    tr, va = split_tuning_validation(cases, validation_ratio=0.25, seed=7)
    assert len(tr) + len(va) == 20 and va
    assert not ({c["id"] for c in tr} & {c["id"] for c in va})
    tr2, va2 = split_tuning_validation(cases, validation_ratio=0.25, seed=7)
    assert tr == tr2 and va == va2
