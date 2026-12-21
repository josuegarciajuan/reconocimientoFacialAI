"""V4.4 Fase 2 — pruebas de los bloques pendientes (U00/U01/U02/U03/U04/U05/U06).

Cada test representa un requisito del plan V4.4 y su comprobacion verificable,
sin datos personales (material sintetico).
"""
from __future__ import annotations

import collections
import base64
import json
import os
import threading
import time

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.identity_service import (
    AutonomousIdentityService, Observation, _Session)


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
    w._hq_identity_lock = threading.RLock()
    return w


# ===========================================================================
# U03-A: RF_HQ_ASSIST_REQUIRE_HQ_OFFER
# ===========================================================================

def test_U03A_require_hq_offer_default_and_precedence(tmp_path, monkeypatch):
    cfg = Config()
    assert cfg.hq_assist_require_hq_offer is True
    (tmp_path / ".env").write_text(
        "RF_HQ_ASSIST_REQUIRE_HQ_OFFER=1\n", encoding="utf-8")
    monkeypatch.delenv("RF_HQ_ASSIST_REQUIRE_HQ_OFFER", raising=False)
    assert Config.from_env(str(tmp_path)).hq_assist_require_hq_offer is True
    monkeypatch.setenv("RF_HQ_ASSIST_REQUIRE_HQ_OFFER", "0")
    assert Config.from_env(str(tmp_path)).hq_assist_require_hq_offer is False


def test_U03A_hq_assist_allowed():
    cfg = Config()
    w = _worker_stub(cfg)
    # V4.5 F09: el flag se activa globalmente; se prueba explicitamente OFF
    # para comprobar el comportamiento V4.3 sin restriccion.
    cfg.hq_assist_require_hq_offer = False
    assert w._hq_assist_allowed({"session_key": "1:15:1"}) is True
    cfg.hq_assist_require_hq_offer = True
    # Flag ON: exige HQ activo en el contexto.
    assert w._hq_assist_allowed({"session_key": "1:15:1",
                                 "hq_active": True}) is True
    assert w._hq_assist_allowed({"session_key": "1:15:1"}) is False
    cfg.hq_capture_enabled = False
    assert w._hq_assist_allowed({"hq_active": True}) is False


# ===========================================================================
# U03-B: diferimiento de nacimiento sin efectos secundarios
# ===========================================================================

def test_U03B_birth_defer_no_side_effects():
    v = _unit([1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    cfg = Config()
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0)
    o = _obs(v, side=20.0)
    s.add(o, float(cfg.identity_session_cos))
    before_pc = int(getattr(svc, "provisional_created", 0))
    d = svc._create_provisional(s, o, defer_birth=True)
    assert str(d.action) == "defer" and d.reason == "hq_birth_wait"
    assert s.person is None
    assert int(getattr(svc, "provisional_created", 0)) == before_pc
    assert d.person is None


def test_U03B_hq_face_region_aspect_mismatch_not_demonstrated():
    from types import SimpleNamespace
    w = _worker_stub(Config())
    face = SimpleNamespace(bbox=(100, 100, 140, 140))
    img = SimpleNamespace(shape=(1520, 2688, 3))
    # 704x576 -> 2688x1520: aspecto distinto sin content_rect => no demostrable.
    ctx = {"ref_size": [704, 576], "bbox": [100, 100, 160, 160]}
    assert w._hq_face_region_hit(face, ctx, img) is None
    # Con content_rect conocido (letterbox/crop) sí se puede mapear.
    ctx2 = {"ref_size": [704, 576], "bbox": [100, 100, 160, 160],
            "content_rect": [0, 0, 2688, 1520]}
    # La cara mapeada (x~382..610, y~264..422) debe caer dentro de la region.
    face_in = SimpleNamespace(bbox=(400, 280, 440, 320))
    assert w._hq_face_region_hit(face_in, ctx2, img) is True


# ===========================================================================
# U02 — geometria precisa
# ===========================================================================

def test_U02_geometry_same_framing_error_le_1px():
    from motor.core import geometry_map as g
    # 640x360 -> 1920x1080 (mismo aspecto, x3)
    tf = g.same_framing_transform((640, 360), (1920, 1080))
    assert tf is not None
    bb = (100, 50, 140, 90)
    mapped = tf.map_bbox(bb)
    assert g.max_bbox_error(mapped, (300, 150, 420, 270)) <= 1.0
    # 704x576 -> 2688x1520: aspecto distinto -> no demostrable
    assert g.same_framing_transform((704, 576), (2688, 1520)) is None
    # con letterbox conocido
    rect = g.letterbox_content_rect((704, 576), (2688, 1520))
    tf2 = g.derive_transform((704, 576), (2688, 1520), mode="letterbox",
                             content_rect=rect)
    assert tf2 is not None
    m2 = tf2.map_bbox((0, 0, 704, 576))
    assert g.max_bbox_error(m2, (rect[0], rect[1], rect[2], rect[3])) <= 1.0


def test_U02_geometry_crop_margin_nested():
    from motor.core import geometry_map as g
    # crop_offset en origen
    tf = g.derive_transform((1920, 1080), (640, 360), mode="scale",
                            crop_offset=(100, 50))
    x1, y1, x2, y2 = tf.map_bbox((200, 150, 300, 250))
    # (200-100)/3=33.33, (150-50)/3=33.33, (300-100)/3=66.67, (250-50)/3=66.67
    assert abs(x1 - 33.333) < 0.01 and abs(y1 - 33.333) < 0.01
    assert abs(x2 - 66.667) < 0.01 and abs(y2 - 66.667) < 0.01
    # regiones anidadas: componer dos transformaciones
    a = g.derive_transform((640, 360), (1280, 720), mode="scale")
    b = g.derive_transform((1280, 720), (1920, 1080), mode="scale")
    comp = a.compose(b)
    assert g.max_bbox_error(comp.map_bbox((0, 0, 640, 360)),
                            (0, 0, 1920, 1080)) <= 1.0
    # márgenes/letterbox: contenido centrado dentro del destino
    rect = g.letterbox_content_rect((640, 360), (640, 480))
    assert rect is not None
    assert abs(rect[1] - 60.0) <= 1.0 and abs(rect[3] - 420.0) <= 1.0


# ===========================================================================
# U02 — procedencia y calidad
# ===========================================================================

def test_U02_provenance_keeps_original_and_marks_unknown():
    from motor.core.image_provenance import (
        build_evidence_provenance, build_quality_record)
    ctx = {"bbox": [10, 20, 50, 60], "frame_shape": (360, 640, 3),
           "source": "hq", "ts": 1000.0, "capture_ts": 999.0,
           "evidence_version": 2}
    dec = {"verdict": "match", "person": "P1", "reason": "match"}
    prov = build_evidence_provenance(
        ctx, dec, original_size=(640, 360), processed_size=(200, 200))
    assert prov["original_width"] == 640 and prov["original_height"] == 360
    assert prov["analysis_width"] == 640 and prov["analysis_height"] == 360
    assert prov["processed_width"] == 200
    assert prov["stream_origin"] == "hq"
    assert prov["ts_origen"] is None  # desconocido, NO se inventa con ts
    assert prov["ts_recepcion"] == 999.0
    assert prov["crop_provenance"]["bbox"] == [10, 20, 50, 60]
    assert "resize" in prov["transformations"]
    assert prov["evidence_version"] == 2
    assert prov["terminal_result"]["verdict"] == "match"
    q = build_quality_record({
        "original_width": 640, "original_height": 360,
        "processed_width": 200, "processed_height": 200,
        "original_sharpness": 123.4}, selection_reason=0.8)
    assert q["native_width"] == 640 and q["final_width"] == 200
    assert q["selection_reason"] == 0.8


def test_U02_sidecar_includes_blocks():
    from motor.stream_inference_worker import build_sidecar
    d = {"person": "P1", "camera_id": "15", "local_id": 1, "ts": 100.0,
         "verdict": "match", "reason": "match", "source": "hq",
         "evidence_version": 1,
         "provenance": {"original_width": 640},
         "temporal": {"captura_origen": None},
         "calidad_evidencia": {"native_width": 640}}
    sc = build_sidecar(d)
    assert sc["provenance"]["original_width"] == 640
    assert sc["temporal"]["captura_origen"] is None
    assert sc["calidad_evidencia"]["native_width"] == 640


def test_U02_evidence_readback(tmp_path):
    from motor.core import evidence_readback as er
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    (ev_dir / "foto1.jpg").write_bytes(b"\xff\xd8fakejpeg\xff\xd9")
    sc = tmp_path / "foto1.jpg.json"
    sc.write_text(json.dumps({"foto_id": "foto1"}), encoding="utf-8")
    res = er.readback_evidence(str(tmp_path), 1, "15", "foto1",
                               sidecar_path=str(sc))
    assert res["exists"] and res["ok"] and res["sidecar_ok"]
    # falta el archivo -> no ok
    res2 = er.readback_evidence(str(tmp_path), 1, "15", "nope")
    assert not res2["exists"] and not res2["ok"]


def test_U02_buffer_release_preserves_evidence(tmp_path):
    from motor.core.stream_buffer import StreamRingBuffer
    from motor.core import evidence_readback as er
    buf = StreamRingBuffer(max_seconds=1.0, max_bytes=1024 * 1024)
    buf.push(1, 100.0, b"jpegdata")
    buf.pin(1)
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    (ev_dir / "f1.jpg").write_bytes(b"jpegdata")
    # liberar el candidato y forzar evicción del buffer
    buf.unpin(1)
    buf.push(2, 1000.0, b"other")
    assert buf.get(1) is None  # el buffer lo desalojó
    res = er.readback_evidence(str(tmp_path), 1, "15", "f1")
    assert res["exists"] and res["ok"]  # la evidencia ya confirmada sigue intacta


# ===========================================================================
# U01 — trazabilidad temporal y correspondencia
# ===========================================================================

def test_U01_temporal_trace_no_overwrite():
    from motor.core import temporal_trace as tt
    tr = tt.build_temporal_trace(captura_origen=123.0, recepcion=124.0)
    assert tr["captura_origen"] == 123.0
    # Un proceso posterior no puede pisar un tiempo conocido.
    tr2 = tt.merge_temporal_trace(tr, {"captura_origen": 999.0,
                                       "candidato": 125.0})
    assert tr2["captura_origen"] == 123.0
    assert tr2["candidato"] == 125.0
    # campos no suministrados quedan desconocidos (None)
    assert tr2["publicacion"] is None
    assert "publicacion" in tr2["desconocidos"]


def test_U01_correspondence_unknown_when_indemonstrable():
    from motor.core.temporal_correspondence import correspond_frames
    # dst a 20 fps; src a 5 fps con dos instantes iniciales distintos.
    dst = [i * 0.05 for i in range(100)]
    src = [0.5 + i * 0.2 for i in range(10)]
    res = correspond_frames(src, dst, max_dt=0.1)
    assert all(r["demonstrable"] for r in res)
    # retraso de recepcion mayor que la tolerancia -> sin correspondencia
    res2 = correspond_frames([1.0], [1.0 + 0.5], max_dt=0.1)
    assert res2[0]["demonstrable"] is False
    # timestamp ausente
    res3 = correspond_frames([None, 1.0], [0.9, 1.0, 1.1], max_dt=0.1)
    assert res3[0]["demonstrable"] is False
    # timestamps repetidos -> ambiguo
    res4 = correspond_frames([1.0], [1.0, 1.0], max_dt=0.1)
    assert res4[0]["demonstrable"] is False
    # frames perdidos: hueco/discontinuidad en dst
    dst_gap = [0.0, 0.05, 0.10, 5.0, 5.05, 5.10]
    res5 = correspond_frames([5.0], dst_gap, max_dt=0.1,
                             gap_factor=3.0)
    assert res5[0]["demonstrable"] is False


def test_U01_synthetic_visual_clock_two_resolutions(tmp_path):
    """Video sintetico con reloj dibujado: conserva procedencia y dimensiones."""
    import cv2
    from motor.core import temporal_correspondence as tc

    def frame(i, w, h):
        img = np.zeros((h, w, 3), dtype=np.uint8)
        cv2.putText(img, f"t={i:03d}", (10, h - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
        return img

    fA = frame(0, 640, 360)
    fB = frame(0, 1920, 1080)
    assert fA.shape[:2] == (360, 640) and fB.shape[:2] == (1080, 1920)
    # La procedencia (id de origen) se conserva en la correspondencia.
    src_ts = [0.0, 0.2, 0.4, 0.6]
    dst_ts = [round(i * 0.05, 3) for i in range(13)]  # 20 fps hasta 0.6
    ids_a = ["a0", "a1", "a2", "a3"]
    ids_b = [f"b{i}" for i in range(13)]
    res = tc.correspond_frames(src_ts, dst_ts, max_dt=0.1,
                               src_ids=ids_a, dst_ids=ids_b)
    assert all(r["src_id"] == ids_a[r["src_idx"]] for r in res)
    assert all(r["demonstrable"] for r in res)


def test_U01_capacidades_fuente():
    from motor.audit.capacidades_fuente import clasificar_capacidad
    assert clasificar_capacidad({
        "historico_almacenado": False}) == "historico_no_disponible"
    assert clasificar_capacidad({
        "historico_almacenado": True,
        "timestamp_origen_verificable": True,
        "interfaz_solo_lectura": True}) == "historico_disponible_verificable"
    assert clasificar_capacidad({
        "historico_almacenado": True,
        "timestamp_origen_verificable": True,
        "interfaz_solo_lectura": False}) == "historico_disponible_incertidumbre"
    assert clasificar_capacidad({
        "historico_almacenado": None}) == "capacidad_no_verificada"


# ===========================================================================
# U00 — cohortes, causas de perdida y series de estabilidad
# ===========================================================================

def test_U00_cohortes_y_status_fuera_de_ventana():
    from motor.audit import embudo_pases as ep
    ledger = [
        {"camera_id": "15", "verdict": "match", "reason": "match",
         "generation": "g1", "ts": 1100.0},
        {"camera_id": "15", "verdict": "discard", "reason": "ttl_expired",
         "generation": "g1", "ts": 1110.0},
        {"camera_id": "15", "verdict": "defer", "reason": "rescue_recovered",
         "generation": "g1", "ts": 1120.0},
        {"camera_id": "15", "verdict": "defer", "reason": "retro_transfer",
         "generation": "g1", "ts": 1130.0},
    ]
    status = {"generation": "g1", "started_at": 100.0, "elapsed_s": 50.0,
              "cameras": [{"camera_id": "15", "events": 99}],
              "candidates": {"pending": 3}}
    # Ventana que empieza DESPUÉS de started_at: el status NO se mezcla.
    rep = ep.construir_embudo(status, ledger, [], "1", generation="g1",
                              since=1050.0, until=1200.0)
    assert rep["status_en_ventana"] is False
    assert rep["total"]["eventos_movimiento"] == 0  # no se suma el status
    coh = rep["cohortes"]
    assert coh["completado"] == 1
    assert coh["expirado"] == 1 and coh["recuperado"] == 1
    assert coh["transferido"] == 1
    # Sin ventana: status sí entra y pending en curso.
    rep2 = ep.construir_embudo(status, ledger, [], "1", generation="g1")
    assert rep2["status_en_ventana"] is True
    assert rep2["total"]["eventos_movimiento"] == 99
    assert rep2["cohortes"]["en_curso"] == 3


def test_U00_causas_perdida():
    from motor.audit import embudo_pases as ep
    ledger = [
        {"verdict": "discard", "reason": "ttl_expired"},
        {"verdict": "discard", "reason": "best_photo_update"},
        {"verdict": "discard", "reason": "decode_error_no_frame"},
        {"verdict": "discard", "reason": "budget_dropped"},
        {"verdict": "discard", "reason": "sink_error_publish_fail"},
        {"verdict": "discard", "reason": "duplicate_already"},
        {"verdict": "discard", "reason": "unknown_only"},
    ]
    c = ep.clasificar_causas_perdida(ledger, {"restarts": 2})
    assert c["caducidad_administrativa"] == 1
    assert c["sustitucion_valida"] == 1
    assert c["material_inexistente"] == 1
    assert c["presupuesto_agotado"] == 1
    assert c["fallo_consumidor"] == 1
    assert c["trabajo_obsoleto_resuelto"] == 1
    assert c["perdida_definitiva"] == 1
    assert c["reinicio"] == 2


def test_U00_estabilidad_pico_drenado_vs_sostenido():
    from motor.audit.estabilidad import construir_series
    # pico que se drena
    drained = [
        {"ts": 0, "pendientes": 2, "edad_max": 1, "entrada": 1, "salida": 1},
        {"ts": 60, "pendientes": 10, "edad_max": 5, "entrada": 9, "salida": 1},
        {"ts": 120, "pendientes": 2, "edad_max": 2, "entrada": 1, "salida": 9},
    ]
    r1 = construir_series(drained)
    assert r1["dinamica"] == "pico_drenado"
    # acumulacion sostenida
    growing = [
        {"ts": 0, "pendientes": 2, "edad_max": 1, "entrada": 1, "salida": 1},
        {"ts": 60, "pendientes": 10, "edad_max": 9, "entrada": 9, "salida": 1},
        {"ts": 120, "pendientes": 25, "edad_max": 20, "entrada": 20, "salida": 3},
    ]
    r2 = construir_series(growing)
    assert r2["dinamica"] == "acumulacion_sostenida"
    assert r2["drenado_tras_pico"] is False


# ===========================================================================
# U04 — contradiccion, retencion y registro
# ===========================================================================

def _emb_row(vec, side=80.0, cam="15", pose="frontal", ts=None):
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


def test_U04_contradiccion_vecino_fuerte(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    other = _unit([0, 1, 0, 0])
    # V4.6 F07: apoyos independientes en origen Y destino (>=2 cada lado).
    va, vb = _unit([1, 0.05, 0, 0]), _unit([1, -0.05, 0, 0])
    vd = _unit([1, 0.06, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(va, side=80.0), _emb_row(vb, side=85.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(vd, side=90.0)],
    })
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        Config()) is True
    # Otra persona "X" se parece MÁS al origen que el destino => contradicción.
    store.add("X", [other], [50.0], ["f"], sources=["test"])
    oa, ob = _unit([0.05, 1, 0, 0]), _unit([-0.05, 1, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(oa, side=80.0), _emb_row(ob, side=85.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(vd, side=90.0)],
    })
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        Config()) is False


def test_U04_retencion_se_registra_y_se_lista(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    import motor.core.gallery_health as gh
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {"S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_impure_dst_guard = True
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        assert cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                              log=lambda *a: None, cfg=cfg) is False
    finally:
        gh.purity_suspect = orig
    from motor.audit import merges_retenidas as mr
    regs = mr.cargar(str(tmp_path / "motor" / "logs" / "merges_retenidas.jsonl"))
    assert len(regs) >= 1
    assert regs[-1]["motivo"] == "destino_impuro_sin_vecino_fuerte"
    assert mr.resumir(regs)["total"] >= 1


def test_U04_historial_no_disponible_registra_retencion(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    _write_evidence(str(tmp_path), 1, {"A": [_emb_row(v)], "B": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("A", [v], [50.0], ["f"], sources=["test"])
    store.add("B", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_singleton_same_cam = True
    assert cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                           {"A", "B"}, set(), []) == []
    regs_path = tmp_path / "motor" / "logs" / "merges_retenidas.jsonl"
    assert regs_path.is_file()
    assert "historial_no_disponible" in regs_path.read_text()


def test_U04_full_decide_quarantine_veto(monkeypatch):
    """Recorrido completo decide(): top-1 impuro NO cede el match al 2º."""
    import motor.core.gallery_health as gh
    a = _unit([1, 0, 0, 0])
    b = _unit([0, 1, 0, 0])
    store = _MiniStore({"A": [a, a], "B": [b, b]})
    cfg = Config()
    cfg.purity_audit = True
    cfg.purity_quarantine = True
    cfg.purity_quarantine_veto = True
    cfg.identity_score_mode = "blend"
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    d = svc.decide(_obs(a, side=80.0, sharp=200.0), local_id=1, camera_id="15",
                   session_key="1:15:1")
    assert str(d.action) == "defer"
    assert d.reason == "purity_quarantine_veto"
    assert getattr(d, "person", None) is None


def test_U04_destino_impuro_con_vecino_fuerte_no_retiene(tmp_path):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    va, vb = _unit([1, 0.05, 0, 0]), _unit([1, -0.05, 0, 0])
    vd = _unit([1, 0.06, 0, 0])
    _write_evidence(str(tmp_path), 1, {
        "S": [_emb_row(va, side=80.0), _emb_row(vb, side=85.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(vd, side=90.0)],
    })
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_impure_dst_guard = True
    orig = gh.purity_suspect
    try:
        gh.purity_suspect = lambda st, cod, th=0.2: cod == "D"
        logs = []
        cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                       log=logs.append, cfg=cfg)
        assert not any("RETENIDA" in l for l in logs)
    finally:
        gh.purity_suspect = orig


# ===========================================================================
# U05 — TTL y orden temporal
# ===========================================================================

def test_U05_ttl_policy_domains():
    from motor.core import ttl_policy as tp
    cfg = Config()
    cl = tp.clasificar_ttl(cfg)
    assert cl["identity_session_ttl_s"]["dominio"] == "inmediatez"
    assert cl["identity_candidate_ttl_s"]["dominio"] == "inmediatez"
    assert cl["evidence_retention_s"]["dominio"] == "evidencia"


def test_U05_historical_does_not_alter_live_order():
    v = _unit([1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(store, Config(), clock=lambda: 200.0)
    # Observacion en directo reciente.
    svc._remember_cam(1, "15", _obs(v, ts=200.0), "P1", 0.9)
    # Operacion historica con ts anterior NO debe pisar el estado en directo.
    svc._remember_cam(1, "15", _obs(v, ts=100.0), "P2", 0.9)
    ts, person, _emb, _score = svc._cam_memory[(1, "15")]
    assert person == "P1" and ts == 200.0
    # Una observacion mas reciente sí actualiza.
    svc._remember_cam(1, "15", _obs(v, ts=250.0), "P3", 0.9)
    assert svc._cam_memory[(1, "15")][1] == "P3"


def test_U05_cam_memory_ttl_expiry():
    v = _unit([1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    cfg = Config()
    cfg.identity_cam_memory_ttl_s = 90.0
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 500.0)
    svc._remember_cam(1, "15", _obs(v, side=80.0, ts=100.0), "P1", 0.9)
    assert svc._cam_match(_obs(v, side=80.0), "15", 1, now=150.0) is not None
    assert svc._cam_match(_obs(v, side=80.0), "15", 1, now=300.0) is None


# ===========================================================================
# U06 — calidad y comparador
# ===========================================================================

def test_U06_comparador_calidad():
    from motor.audit.comparar_calidad import comparar_pares
    pares = [{
        "caso": "c1",
        "antes": {"native_width": 640, "final_width": 320, "sharpness": 10.0,
                  "noise": 5.0, "provenance": {"sr_applied": False}},
        "despues": {"native_width": 640, "final_width": 640, "sharpness": 15.0,
                    "noise": 4.0, "provenance": {"sr_applied": True}},
        "clasificacion_antes": "match", "clasificacion_despues": "match",
    }]
    res = comparar_pares(pares)
    assert res["n"] == 1
    r = res["resultados"][0]
    assert r["visual"]["native_width_igual"] is True
    assert r["visual"]["sharpness_delta"] == 5.0
    assert r["visual"]["original_conservado"] is True
    assert r["clasificacion"]["misma_clasificacion"] is True
    assert r["clasificacion"]["reconstruccion_generativa_usada"] is False
