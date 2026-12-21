"""Regresión V4/S10 — selección temporal, resolución nativa y evidencia final.

Cubre geometría (2688×1520→672×380, cara 24×30→96×120, error ≤1 px, bordes y
ROI anidada), selección económica sin doble codificación, primer fotograma
protegido, conservación de alternativas diversas con presupuesto y sin copias
redundantes, penalizaciones de ruido/saturación/recorte/compresión, nitidez a
escala comparable, no sumar puntos por interpolar, evidencia ganadora realmente
guardada y leída de disco (incluso sin HQ pendiente) con actualización
idempotente/versionada de la MISMA foto, separación de pistas y evaluación
ciega aleatoria con empates y n.
"""
from __future__ import annotations

import json
import threading
import types

import cv2
import numpy as np
import pytest

from motor.core import quality as q
from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.config import Config
from motor.core.frame_quality import BestPhotoReserve
from motor.core.hq_capture import HQCaptureManager
from motor.core.quality_reference import (
    split_tuning_validation, tally_blind_eval, write_blind_eval_manifest)
from motor.core.stream_buffer import NativeResolutionFrame, StreamRingBuffer
from motor.local_publication_sink import PublicationSink
from motor.stream_inference_worker import (
    InferenceWorker, evidence_jpeg, file_publisher)
from motor.stream_camera_worker import CameraWorker
import motor.photo_worker as pw


# ------------------------------------------------------------------ helpers

@pytest.fixture(autouse=True)
def _f9_on(monkeypatch):
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")


def _smooth_face(seed=1):
    y, x = np.mgrid[0:120, 0:120]
    base = (80 + 40 * np.sin(x / 12.0) + 30 * np.cos(y / 15.0)).astype(np.uint8)
    img = np.dstack([base, base, base]).copy()
    cv2.circle(img, (60, 55), 32, (190, 170, 160), -1)
    cv2.circle(img, (48, 48), 5, (30, 30, 30), -1)
    cv2.circle(img, (72, 48), 5, (30, 30, 30), -1)
    cv2.line(img, (46, 72), (74, 72), (60, 20, 20), 2)
    return img

def _textured(side=120, seed=1, noise=0, blur=0.0):
    rng = np.random.default_rng(seed)
    img = rng.integers(30, 230, (side, side, 3), dtype=np.uint8)
    img[::4, ::4] = 255
    img[1::4, 1::4] = 10
    if blur:
        img = cv2.GaussianBlur(img, (0, 0), blur)
    if noise:
        n = rng.integers(-noise, noise + 1, img.shape, dtype=np.int16)
        img = np.clip(img.astype(np.int16) + n, 0, 255).astype(np.uint8)
    return img


def _face_box(bbox, det=0.9, yaw=0.0, pitch=0.0, kps=None):
    return types.SimpleNamespace(
        bbox=tuple(bbox), det_score=float(det), pose=(yaw, pitch, 0.0), kps=kps)


def _obs(key="a:0", side=90.0, sharp=90.0, ts=1000.0, cam="17"):
    return types.SimpleNamespace(
        key=key, face_side=float(side), sharpness_norm=float(sharp),
        sharpness=float(sharp), ts=float(ts), camera_id=str(cam),
        det_score=0.9, pose=tuple([0.0, 0.0, 0.0]))


def _jpeg(img, quality=95):
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    return buf.tobytes()


def _worker_f9(sink=None, generation="g1"):
    w = InferenceWorker.__new__(InferenceWorker)
    w._base_cfg = Config()
    w._tls = threading.local()
    w._best_photo_pools = {}
    w._best_photo_weights = None
    w._best_photo_last = {}
    w._published_evidence = {}
    w._best_photo_pending_update = {}
    w._best_photo_state_lock = threading.RLock()
    w._decision_lock = threading.RLock()
    w._publish_lock = threading.RLock()
    w._media_lock = threading.RLock()
    w._evidence_best_quality = {}
    w.identity = types.SimpleNamespace(close=lambda key: None)
    for c in ("best_photo_offered", "best_photo_selected",
              "best_photo_alternatives", "best_photo_invalid_kept",
              "best_photo_released_bytes", "best_photo_persisted",
              "best_photo_updates", "best_photo_up_to_date",
              "best_photo_errors", "decode_calls", "encode_calls",
              "evidence_tracks_closed", "publish_skipped_stale",
              "late_published", "processed", "faces", "matches",
              "provisional", "reinforced", "deferred", "discarded",
              "errors", "low_calls", "high_calls", "escalated",
              "low_negatives", "admitted", "admission_skipped",
              "torso_admitted", "profile_resolved", "birth_checked",
              "birth_would_assign", "birth_ambiguous", "birth_assigned",
              "hq_queued", "objects_suppressed", "lock_wait_s",
              "symmetry_used", "apariencia_hits", "hq_faces",
              "rescue_storage_rejected", "hq_storage_rejected",
              "detect_roi", "body_redetected", "calidad_fiable_accepts"):
        if c == "lock_wait_s":
            setattr(w, c, 0.0)
        elif c not in ("processed", "faces", "matches", "provisional",
                       "reinforced", "deferred", "discarded", "errors",
                       "low_calls", "high_calls", "escalated",
                       "low_negatives"):
            setattr(w, c, 0)
    w.local_id = 1
    w.generation = str(generation)
    w.sink = sink
    w._tracks = {}
    w._next_tid = 0
    w._hq_media_pending = {}
    w._hq_frames = {}
    w._evidence_policy = None
    w._pose_cache = {}
    w._torso_cache = {}
    w._recent_passes = []
    w._recent_lock = threading.Lock()
    w.evidence = None
    w._last_publish_ts = {}
    w._last_done = {}
    w.evidence_state_counts = {}
    w._optional_worker = None
    w._optional_ready = False
    w._optional_start_lock = threading.Lock()
    w._rescue_material = {}
    w._rescue_queue = None
    w._resource_governor = None
    w.resource_governor = None
    w.storage_protection = None
    w.decode = staticmethod(lambda b: cv2.imdecode(
        np.frombuffer(b, dtype=np.uint8), cv2.IMREAD_COLOR))
    w.encode = lambda img, quality=95: _jpeg(img, quality)
    w.crop = lambda img, face: np.asarray(img)[
        int(face.bbox[1]):int(face.bbox[3]),
        int(face.bbox[0]):int(face.bbox[2])].copy()
    w.review_root = ""
    w._evidence_policy = None
    w.identity = types.SimpleNamespace(
        close=lambda key: None, take_pending=lambda: [],
        decide=lambda *a, **k: types.SimpleNamespace(
            action="discard", reason="sin_face", person=None, score=0.0,
            second=0.0, second_person=None, candidates=[]),
        secure_threshold=lambda: 0.55, flush=lambda: None,
        tick=lambda **k: False, stats=lambda: {},
        candidates_to_dict=lambda: {})
    w.cfg = Config()
    return w


def _decision():
    return types.SimpleNamespace(
        action="discard", reason="sin_cara", person=None, score=0.0,
        second=0.0, second_person=None, candidates=[],
        observations=0, profile_only=False, evidence_state="",
        evidence_reason="sin_cara", representative=None)


def _ctx(crop, frame, sesion="1:17:1", ts=1000.0, rep_key="k0"):
    return {
        "sin_rostro": True, "crop": crop, "frame": frame,
        "event_id": "ev1", "camera_id": "17", "local_id": 1,
        "ts": ts, "bbox": [10.0, 10.0, 60.0, 60.0], "frame_idx": 0,
        "side": 50.0, "pose": None, "yaw": 0.0, "pitch": 0.0,
        "det_score": 0.9, "session_key": sesion, "rep_key": rep_key,
        "sharpness": 80.0, "face_bbox": None, "body_track_key": None,
        "body_bbox": None, "frame_shape": (120, 120, 3), "capture_ts": ts,
        "late": True, "evidence_version": 1, "photo_score": 0.5,
    }


# --------------------------------------------------- 1. geometría nativa/ROI

def test_s10_geometria_2688x1520_cara_24x30_error_1px_y_landmarks():
    original = np.zeros((1520, 2688, 3), dtype=np.uint8)
    analysis = np.zeros((380, 672, 3), dtype=np.uint8)
    nf = NativeResolutionFrame(
        original=original, original_size=(2688, 1520),
        analysis=analysis, analysis_size=(672, 380))
    assert (nf.scale_x, nf.scale_y) == pytest.approx((4.0, 4.0))
    box = (100.0, 80.0, 124.0, 110.0)  # 24x30 en análisis
    orig = nf.to_original_box(box)
    assert orig == pytest.approx((400.0, 320.0, 496.0, 440.0), abs=1e-6)
    w, h = orig[2] - orig[0], orig[3] - orig[1]
    assert round(w) == 96 and round(h) == 120
    # Landmarks transformados UNA sola vez con la misma matriz.
    pts = nf.to_original_points([(100.0, 80.0), (112.0, 95.0), (124.0, 110.0)])
    assert pts[0] == pytest.approx((400.0, 320.0), abs=1.0)
    assert pts[1] == pytest.approx((448.0, 380.0), abs=1.0)
    assert pts[2] == pytest.approx((496.0, 440.0), abs=1.0)
    # Inversa exacta y bordes clampeados.
    assert nf.to_analysis_box(orig) == pytest.approx(box, abs=1e-6)
    borde = nf.to_original_box((-10, -5, 700, 400))
    assert borde[0] == 0.0 and borde[1] == 0.0
    assert borde[2] <= 2688.0 and borde[3] <= 1520.0
    # Recorte extraído del original: tamaño nativo real, no interpolado.
    crop, meta = nf.extract_face(box)
    assert crop.shape[:2] == (120, 96)
    assert meta["antes_de_ampliar"] == (96, 120)


def test_s10_roi_anidada_no_aplica_dos_veces_el_desplazamiento():
    original = np.zeros((900, 1200, 3), dtype=np.uint8)
    analysis1 = np.zeros((450, 600, 3), dtype=np.uint8)
    outer = NativeResolutionFrame.from_original(original, analysis=analysis1)
    inner = NativeResolutionFrame.from_crop(
        analysis1, (100, 50, 300, 250), analysis_size=(100, 100))
    from motor.core.stream_buffer import compose_geometry, transform_box_to_original
    comp = compose_geometry({
        "analysis_size": outer.analysis_size,
        "original_size": outer.original_size,
        "region_size": outer.region_size, "crop_origin": outer.crop_origin,
        "scale_x": outer.scale_x, "scale_y": outer.scale_y,
    }, {
        "analysis_size": inner.analysis_size,
        "original_size": inner.original_size,
        "region_size": inner.region_size, "crop_origin": inner.crop_origin,
        "scale_x": inner.scale_x, "scale_y": inner.scale_y,
    })
    got = transform_box_to_original(
        (10, 10, 20, 20), analysis_size=comp["analysis_size"],
        original_size=comp["original_size"], region_size=comp["region_size"],
        crop_origin=comp["crop_origin"])
    assert got == pytest.approx((240.0, 140.0, 280.0, 180.0), abs=1e-6)


def test_s10_hq_conserva_resolucion_nativa_y_evidencia_jpeg_ida_vuelta():
    frame = np.zeros((1000, 1500, 3), dtype=np.uint8)
    frame[100:600, 150:900] = 120
    # Marca sintética para comprobar ida/vuelta JPEG sin ambigüedad.
    frame[300:340, 400:440] = 250
    roi = (0.1, 0.1, 0.6, 0.6)
    cfg = types.SimpleNamespace(hq_max_crop_side=640,
                                hq_capture_enabled=True)
    import os
    old = os.environ.get("RF_PRESERVE_NATIVE_RESOLUTION")
    os.environ["RF_PRESERVE_NATIVE_RESOLUTION"] = "1"
    try:
        fake = types.SimpleNamespace(
            IMWRITE_JPEG_QUALITY=1, INTER_AREA=3,
            imencode=lambda ext, img, params=None: (
                True, types.SimpleNamespace(tobytes=lambda: b"jpeg")))
        crop, jpeg = HQCaptureManager(
            on_frame=lambda *a, **k: None, cfg=cfg)._crop_jpeg(fake, frame, roi)
        assert crop.shape[:2] == (500, 750)  # nativo, no 640
        assert jpeg == b"jpeg"
    finally:
        if old is None:
            os.environ.pop("RF_PRESERVE_NATIVE_RESOLUTION", None)
        else:
            os.environ["RF_PRESERVE_NATIVE_RESOLUTION"] = old
    # JPEG ida/vuelta y lectura de evidencia final en disco.
    cfg2 = types.SimpleNamespace(save_original_frame=True,
                                 evidence_max_side=1280,
                                 evidence_jpeg_quality=88)
    raw = evidence_jpeg(frame, cfg2)
    assert raw
    dec = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    assert dec is not None
    assert dec.shape == (853, 1280, 3)  # 1500x1000 escalado solo a 1280
    # La marca clara sigue siendo reconocible tras la ida/vuelta.
    assert float(dec[262:284, 347:370].mean()) > 180


# ------------------------------------------- 2. selección económica/temporal

class _Motion:
    def process(self, frame):
        return (1, True)


def test_s10_primer_frame_protegido_y_una_sola_codificacion_por_candidato():
    buf = StreamRingBuffer(max_seconds=60, max_bytes=10_000_000)
    encodes = []
    qualities = []
    clock = [1000.0]
    sel = CandidateSelector(SelectorConfig(
        bucket_ms=500, max_alt_per_bucket=2, min_gap_ms=0))

    def enc(frame):
        encodes.append(frame)
        return b"J" * 120

    def qual(frame):
        qualities.append(1)
        raise RuntimeError("fallo de calidad simulado")

    emitted = []
    w = CameraWorker(
        local_id=1, camera_id="17", buffer=buf, selector=sel,
        on_candidate=emitted.append, on_event_closed=lambda e: None,
        motion_detector=_Motion(), encoder=enc, resize=lambda f: f,
        quality_fn=qual, candidate_jpeg_quality=0, clock=lambda: clock[0],
        buffer_fps=2.0, fps=8)
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    out = w.process_frame(frame)
    # El primer fotograma se emite aunque el analizador de calidad falle.
    assert len(out) == 1 and emitted == out
    assert w.quality_errors == 1
    # Una sola codificación (antes: q80 búfer + q94 candidato).
    assert len(encodes) == 1 and w.jpeg_encodes == 1
    assert buf.get(0) is not None and buf.get(0).pinned
    assert buf.get(0).jpeg == b"J" * 120
    # Segundo frame dentro del mismo cubo, sin mejora: no es candidato; a
    # buffer_fps=2 no toca codificar aún otro (respeta cadencia del búfer).
    clock[0] += 0.1
    assert w.process_frame(frame) == []
    assert len(encodes) == 1


def test_s10_calidad_facial_se_reutiliza_y_separa_de_calidad_global(monkeypatch):
    w = _worker_f9()
    img = _textured(seed=3)
    face = _face_box((10, 10, 110, 110))
    obs = _obs("a:0", side=90.0, sharp=90.0)
    ps, _feat, _side = w._photo_score_for_face(img, face, face.bbox, obs,
                                               global_quality=0.42)
    calls = {"n": 0}
    orig_extract = q.extract_photo_features

    def spy(*a, **k):
        calls["n"] += 1
        return orig_extract(*a, **k)
    monkeypatch.setattr(q, "extract_photo_features", spy)
    w._offer_best_photo("1:17:1", img, face, face.bbox, obs,
                        global_quality=0.42, photo_score=ps)
    assert calls["n"] == 0  # se reutilizó la medida ya calculada
    cand = w._best_photo_pools["1:17:1"].candidates()[0]
    assert cand.metadata["global_quality"] == pytest.approx(0.42)
    assert cand.metadata["face_quality"] == pytest.approx(ps.score)
    assert cand.global_quality == pytest.approx(0.42)
    assert cand.global_score == pytest.approx(ps.score)


# ----------------------------------------------- 3. calidad y penalizaciones

def test_s10_penaliza_ruido_saturacion_recorte_y_compresion_sin_premiar_interpolacion():
    base = _smooth_face()
    face = _face_box((20, 15, 100, 110))
    limpio = q.score_face_photo(base, face, native_side_px=80)
    # Ruido
    rng_n = np.random.default_rng(2)
    ruidoso = np.clip(
        base.astype(np.int16)
        + rng_n.integers(-28, 29, base.shape, dtype=np.int16),
        0, 255).astype(np.uint8)
    s_ruido = q.score_face_photo(ruidoso, face, native_side_px=80)
    assert s_ruido.score < limpio.score
    # Saturación/quemado
    quemado = base.copy()
    quemado[25:100, 25:100] = 255
    sat = q.score_face_photo(quemado, face, native_side_px=80)
    assert sat.score < limpio.score
    # Recorte: cara cortada por el borde del fotograma.
    cortada = _face_box((0, 0, 96, 96))
    q_crop = q.score_face_photo(base, cortada, native_side_px=96)
    assert q_crop.features["_crop_quality"] < 1.0
    # Compresión (bloques 8x8)
    rng = np.random.default_rng(4)
    bloques = rng.integers(30, 230, (8, 8, 3), dtype=np.uint8)
    blocky = np.repeat(np.repeat(bloques, 16, axis=0), 16, axis=1)
    face_b = _face_box((8, 8, 120, 120))
    assert (q.compression_artifact_score(blocky, face_b.bbox)
            < q.compression_artifact_score(base, face.bbox))
    # Interpolación no suma puntos.
    real = q.score_photo_features(q.PhotoFeatures(
        native_side_px=120, sharpness_norm=90, det_score=0.9, visibility=1,
        compression=1))
    interp = q.score_photo_features(q.PhotoFeatures(
        native_side_px=120, sharpness_norm=90, det_score=0.9, visibility=1,
        compression=1, upscale_factor=2.0))
    assert real.score > interp.score
    # Nitidez a escala comparable: la misma cara a 32 y a 96 px se normaliza
    # al mismo tamaño de referencia antes de medir (no depende del tamaño).
    crop_g = cv2.cvtColor(base[15:110, 20:100], cv2.COLOR_BGR2GRAY)
    small = cv2.resize(crop_g, (32, 32), interpolation=cv2.INTER_AREA)
    big = cv2.resize(crop_g, (96, 96), interpolation=cv2.INTER_LINEAR)
    hs, ws = small.shape[:2]
    hb, wb = big.shape[:2]
    fs = q.face_sharpness_norm(small, _face_box((0, 0, ws, hs)))
    fb = q.face_sharpness_norm(big, _face_box((0, 0, wb, hb)))
    # Ambas se miden a 96 px; la pequeña interpolada NO iguala el detalle real
    # de la grande (no se premia interpolar).
    assert 0.0 < fs < fb
    same = q.face_sharpness_norm(big.copy(), _face_box((0, 0, wb, hb)))
    assert same == pytest.approx(fb)


# ----------------------------------- 4. alternativas diversas y redundancia

def test_s10_reserva_cuatro_roles_presupuesto_y_sin_copias_de_la_misma_imagen():
    pool = BestPhotoReserve(max_bytes=10_000)
    shared = b"S" * 300
    # Misma imagen ofrecida con métricas distintas: no ocupa dos roles.
    assert pool.offer("g", shared, global_score=0.80, native_side_px=60,
                      sharpness_norm=80, frontality=0.80, exposure=0.5,
                      fingerprint="f" * 64)
    assert pool.offer("dup", shared, global_score=0.79, native_side_px=200,
                      sharpness_norm=200, frontality=1.0, exposure=1.0,
                      fingerprint="f" * 64) is False
    assert len(pool) == 1
    # Cuatro roles diversos: global, nítida, exposición/frontalidad, resolución.
    assert pool.offer("sharp", b"a" * 200, global_score=0.60,
                      native_side_px=50, sharpness_norm=180, frontality=0.5,
                      exposure=0.4, fingerprint="a" * 64)
    assert pool.offer("expo", b"b" * 200, global_score=0.55,
                      native_side_px=55, sharpness_norm=60, frontality=0.9,
                      exposure=1.0, fingerprint="b" * 64)
    assert pool.offer("res", b"c" * 200, global_score=0.58,
                      native_side_px=180, sharpness_norm=70, frontality=0.6,
                      exposure=0.5, fingerprint="c" * 64)
    ids = {c.candidate_id for c in pool}
    assert ids == {"g", "sharp", "expo", "res"}
    assert len(pool) == 4
    res = pool.select()
    assert res.best_photo.candidate_id == "g"  # original mejor general
    # Presupuesto: una quinta válida que no gana rol no entra; reserva nueva
    # con tope de bytes conserva la mejor global y no excede.
    small = BestPhotoReserve(max_bytes=450)
    assert small.offer("uno", b"x" * 300, global_score=0.9,
                       fingerprint="1" * 64)
    small.offer("dos", b"y" * 300, global_score=0.5,
                native_side_px=300, fingerprint="2" * 64)
    assert small.memory_bytes() <= 450
    assert small.select().best_photo.candidate_id == "uno"
    assert small.budget_dropped >= 1


def test_s10_borrosa_a_nitida_y_cierre_sin_hq_guarda_ganadora_en_disco(tmp_path):
    w = _worker_f9()
    pub = file_publisher(str(tmp_path))
    sink = PublicationSink(str(tmp_path / "ledger.jsonl"), pub, "g1")
    w.sink = sink
    w.review_root = str(tmp_path)
    sharp = _smooth_face()
    blur = cv2.GaussianBlur(sharp, (15, 15), 4.0)
    face = _face_box((10, 10, 110, 110))
    crop_blur = _jpeg(blur[10:110, 10:110], 88)
    frame_blur = _jpeg(blur, 80)
    crop_sharp = _jpeg(sharp[10:110, 10:110], 88)
    frame_sharp = _jpeg(sharp, 80)
    # 1) Evidencia inicial (borrosa) publicada normalmente.
    w._offer_best_photo("1:17:1", blur, face, face.bbox,
                        _obs("ev:0:0", side=100, sharp=40, ts=1000.0),
                        crop_payload=crop_blur, frame_bytes=frame_blur,
                        global_quality=0.20)
    w._apply_decision(_decision(), _ctx(crop_blur, frame_blur))
    assert sink.stats()["applied"] == 1
    foto_id_1 = w._published_evidence["1:17:1"]["foto_id"]
    # 2) Llega una candidata NÍTIDA de la misma pista. Sin HQ pendiente.
    w._offer_best_photo("1:17:1", sharp, face, face.bbox,
                        _obs("ev:1:0", side=100, sharp=130, ts=1001.0),
                        crop_payload=crop_sharp, frame_bytes=frame_sharp,
                        global_quality=0.80)
    assert w._hq_media_pending == {}
    w._finalize_best_photo_track("1:17:1")
    # La ganadora se persistió actualizando la MISMA foto (misma foto_id).
    assert w.best_photo_selected >= 1
    assert w.best_photo_updates >= 1
    assert w._published_evidence["1:17:1"]["foto_id"] == foto_id_1
    assert w._published_evidence["1:17:1"]["version"] == 2
    # Leer la evidencia final de disco: recorte ganador + frame ganador.
    album_dir = tmp_path / "motor" / "caras" / "1" / "17" / "sin_rostro"
    album = list(album_dir.glob("*.jpg"))
    assert len(album) == 1
    assert album[0].read_bytes() == crop_sharp
    ev = tmp_path / "motor" / "photo_evidence" / "1" / "17" / (
        foto_id_1 + ".jpg")
    assert ev.read_bytes() == frame_sharp
    sidecar = json.loads((album[0].with_name(album[0].name + ".json"))
                         .read_text(encoding="utf-8"))
    assert sidecar["evidence_version"] == 2
    assert sidecar["best_photo"]["score"] > sidecar["best_photo"][
        "previous_score"]
    assert sidecar["best_photo"]["derived"] is False
    # Idempotencia: no hay pending que re-aplicar y un reintento de la misma
    # versión no crea otra foto.
    assert w._publish_best_photo_update("1:17:1") is False
    assert len(list(album_dir.glob("*.jpg"))) == 1
    # 3) Una candidata igual/peor no reemplaza la evidencia ya guardada.
    w._offer_best_photo("1:17:1", blur, face, face.bbox,
                        _obs("ev:2:0", side=100, sharp=20, ts=1002.0),
                        crop_payload=crop_blur, frame_bytes=frame_blur,
                        global_quality=0.10)
    w._finalize_best_photo_track("1:17:1")
    assert w.best_photo_up_to_date >= 1
    assert list(album_dir.glob("*.jpg"))[0].read_bytes() == crop_sharp


def test_s10_derivado_no_reemplaza_original_ganador_y_no_mezcla_pistas(tmp_path):
    w = _worker_f9(sink=PublicationSink(
        str(tmp_path / "l.jsonl"), file_publisher(str(tmp_path)), "g1"))
    w.review_root = str(tmp_path)
    img = _textured(seed=7)
    face = _face_box((10, 10, 110, 110))
    crop_a = _jpeg(img[:80, :80], 90)
    frame_a = _jpeg(img, 80)
    # Pista A publicada y con dos candidatas (original y derivado mejor).
    w._offer_best_photo("1:17:1", img, face, face.bbox,
                        _obs("a:0", side=100, sharp=100, ts=1000.0),
                        crop_payload=crop_a, frame_bytes=frame_a)
    w._apply_decision(_decision(), _ctx(crop_a, frame_a, sesion="1:17:1"))
    w._offer_best_photo("1:17:1", img, face, face.bbox,
                        _obs("a:1", side=100, sharp=110, ts=1001.0),
                        crop_payload=crop_a, frame_bytes=frame_a)
    # Añadir un derivado directo a la reserva no cambia el original ganador.
    pool = w._best_photo_pools["1:17:1"]
    pool.offer("der", b"D" * 100, derived=True, global_score=0.99,
               native_side_px=120, sharpness_norm=200, fingerprint="d" * 64)
    # Pista B no se contamina con A.
    w._offer_best_photo("1:17:2", img, face, face.bbox,
                        _obs("b:0", side=90, sharp=90, ts=1000.0),
                        crop_payload=crop_a, frame_bytes=frame_a)
    assert set(w._best_photo_pools) == {"1:17:1", "1:17:2"}
    w._finalize_best_photo_track("1:17:1")
    res = w._best_photo_last
    assert res["best_photo"]["derived"] is False
    assert res["session_key"] == "1:17:1"
    assert "1:17:2" in w._best_photo_pools
    w._finalize_best_photo_track("1:17:2")
    assert w._best_photo_pools == {}


# ------------------------------------------------ 5. evaluación ciega (n/empate)

def test_s10_evaluacion_ciega_aleatoria_empates_y_n(tmp_path):
    pairs = []
    for i in range(10):
        a = tmp_path / f"orig_{i}.jpg"
        b = tmp_path / f"nuevo_{i}.jpg"
        a.write_bytes(_jpeg(_textured(seed=20 + i, blur=3), 85))
        b.write_bytes(_jpeg(_textured(seed=20 + i), 92))
        pairs.append({"case_id": f"c{i}", "original": str(a), "new": str(b)})
    man_p = tmp_path / "manifest.json"
    key_p = tmp_path / "key.json"
    out = write_blind_eval_manifest(pairs, str(man_p), str(key_p),
                                    seed=123, require_existing=True)
    assert out["n"] == 10
    manifest = json.loads(man_p.read_text(encoding="utf-8"))
    key = json.loads(key_p.read_text(encoding="utf-8"))
    assert len(manifest) == 10 and len(key) == 10
    # La aleatorización usa ambos órdenes y no revela el origen en el manifiesto.
    assert {k["orden"] for k in key} == {"nuevo_A", "original_A"}
    for row in manifest:
        assert "original" not in row and "new" not in row
        assert row["respuesta"] is None
    # Respuestas ficticias de prueba: empates y ambas inválidas se cuentan.
    manifest[0]["respuesta"] = "empate"
    manifest[1]["respuesta"] = "ambas_invalidas"
    for row in manifest[2:7]:
        row["respuesta"] = "A_mejor"
    for row in manifest[7:]:
        row["respuesta"] = "B_mejor"
    t = tally_blind_eval(manifest, key)
    assert t["n"] == 10 and t["respondidos"] == 10
    assert t["empate"] == 1 and t["ambas_invalidas"] == 1
    assert t["original_mejor"] + t["nuevo_mejor"] == 8
    tr, va = split_tuning_validation(
        [{"id": i} for i in range(10)], validation_ratio=0.3, seed=9)
    assert not ({x["id"] for x in tr} & {x["id"] for x in va})


def test_s10_photo_worker_reutiliza_indice_y_elige_nitida(monkeypatch):
    sharp = _textured(side=120, seed=8)
    blur = cv2.GaussianBlur(sharp, (15, 15), 4.0)
    pairs = [(blur, (10, 10, 110, 110)), (sharp, (10, 10, 110, 110))]
    monkeypatch.setenv("RF_BEST_PHOTO_V3", "1")
    calls = {"n": 0}
    orig = pw.select_best_pair_index

    def spy(p, cfg=None):
        calls["n"] += 1
        return orig(p, cfg)
    monkeypatch.setattr(pw, "select_best_pair_index", spy)
    idx = pw.select_best_pair_index(pairs)
    assert idx == 1
    pw.apply_adaptive_enhancement(pairs, Config(), best_index=idx)
    assert calls["n"] == 1  # reutiliza el índice, no vuelve a puntuar
