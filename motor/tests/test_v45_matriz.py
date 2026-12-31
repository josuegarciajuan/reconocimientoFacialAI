"""RF V4.5 — matriz obligatoria V4501-V4536 + F06/F07/F10 (integracion real).

Continua la reproduccion D01-D08 de test_v45_integracion.py. Cada escenario se
ejecuta contra los componentes reales (sink, servicio de identidad, worker,
buffer, monitorizacion, smoke) con material sintetico en directorios temporales.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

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
        self._encs = {k: np.asarray(v, dtype=np.float32)
                      for k, v in encs.items()}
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


def _obs(vec, side=120.0, sharp=300.0, det=1.0, ts=100.0, key="k",
         camera_id="", event_id="e1", generation="g1"):
    return Observation(embedding=_unit(vec), sharpness=float(sharp),
                       det_score=float(det), face_side=float(side),
                       ts=float(ts), key=str(key), pose="frontal",
                       camera_id=camera_id, event_id=event_id,
                       generation=generation)


def _svc_session(vec=None):
    v = _unit(vec if vec is not None else [1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(store, Config(), clock=lambda: 100.0)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    return svc, s, v


def _real_worker(cfg=None, tmp_path=None):
    from motor.stream_inference_worker import InferenceWorker
    return InferenceWorker(
        broker=None, supervisor=None, buffer_for=lambda *a: None,
        release=lambda *a: None, store=None, cfg=cfg or Config(), sink=None,
        review_root=str(tmp_path) if tmp_path else None, local_id=1,
        generation="g1")


# ===========================================================================
# Publicación / idempotencia (V4504, V4505, V4506, V4526, V4528)
# ===========================================================================

def test_V4504_publicacion_fallida_y_reintento(tmp_path):
    from motor.local_publication_sink import PublicationSink
    calls = {"n": 0}

    def pub(dec):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("fallo simulado")

    sink = PublicationSink(str(tmp_path / "ledger.json"), pub, "g1")
    assert sink.apply({"key": "k1", "generation": "g1"}) == "error"
    assert sink.applied == 0 and sink.errors == 1
    # Reintento: ahora publica.
    assert sink.apply({"key": "k1", "generation": "g1"}) == "applied"
    assert sink.applied == 1


def test_V4505_caida_tras_escribir_antes_del_acuse(tmp_path):
    from motor.local_publication_sink import PublicationSink
    marker_dir = tmp_path / "side_effects"
    marker_dir.mkdir()

    def pub_write_then_crash(dec):
        p = marker_dir / dec["key"]
        if not p.exists():
            p.write_text("hecho", encoding="utf-8")
        raise RuntimeError("caida antes del acuse")

    sink1 = PublicationSink(str(tmp_path / "ledger.json"),
                            pub_write_then_crash, "g1")
    assert sink1.apply({"key": "k1", "generation": "g1"}) == "error"
    # Reconstruir el sink (simula reinicio): no hay acuse -> reintento.
    def pub_idempotente(dec):
        p = marker_dir / dec["key"]
        if not p.exists():
            p.write_text("hecho", encoding="utf-8")

    sink2 = PublicationSink(str(tmp_path / "ledger.json"),
                            pub_idempotente, "g1")
    assert sink2.apply({"key": "k1", "generation": "g1"}) == "applied"
    # El escritor idempotente evita duplicado fisico.
    assert len(list(marker_dir.iterdir())) == 1


def test_V4506_duplicado_tras_reiniciar(tmp_path):
    from motor.local_publication_sink import PublicationSink
    aplicados = []
    ledger = str(tmp_path / "ledger.json")
    sink1 = PublicationSink(ledger, lambda d: aplicados.append(d["key"]), "g1")
    assert sink1.apply({"key": "k1", "generation": "g1"}) == "applied"
    # Reconstruir sink (reinicio) con el mismo ledger -> duplicado.
    sink2 = PublicationSink(ledger, lambda d: aplicados.append(d["key"]), "g1")
    assert sink2.apply({"key": "k1", "generation": "g1"}) == "duplicate"
    assert aplicados == ["k1"]


def test_V4528_ausencia_doble_publicacion(tmp_path):
    from motor.local_publication_sink import PublicationSink
    efectos = []

    def pub(dec):
        efectos.append(dec["key"])

    sink = PublicationSink(str(tmp_path / "ledger.json"), pub, "g1")
    r1 = sink.apply({"key": "k2", "generation": "g1"})
    r2 = sink.apply({"key": "k2", "generation": "g1"})
    assert r1 == "applied" and r2 == "duplicate"
    assert efectos == ["k2"] and sink.applied == 1


def test_V4526_error_escritura_sin_confirmacion_ficticia(tmp_path):
    from motor.local_publication_sink import PublicationSink
    sink = PublicationSink(
        str(tmp_path / "ledger.json"),
        lambda d: (_ for _ in ()).throw(RuntimeError("disco lleno")), "g1")
    assert sink.apply({"key": "k3", "generation": "g1"}) == "error"
    assert sink.applied == 0
    # Y confirm_with_hq no cuenta exito si el escritor no aplica.
    svc, s, v = _svc_session()
    r = svc.confirm_with_hq(_obs(v), session_key="1:15:7", event_id="e1",
                            idempotency_key="khq")
    assert r["status"] == "confirmed"
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 0
    svc.release_hq_confirmation("khq", applied=False, reason="sink_error")
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 0


# ===========================================================================
# Procedencia (V4507-V4510, V4514)
# ===========================================================================

def test_V4507_camara_incorrecta():
    svc, s, v = _svc_session()
    r = svc.confirm_with_hq(_obs(v), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="99",
                            idempotency_key="cam")
    assert r["status"] == "provenance_mismatch" and r["reason"] == "camara_distinta"
    assert s.person == "P1"


def test_V4508_local_incorrecto():
    svc, s, v = _svc_session()
    r = svc.confirm_with_hq(_obs(v), session_key="1:15:7", event_id="e1",
                            local_id=2, camera_id="15",
                            idempotency_key="loc")
    assert r["status"] == "provenance_mismatch" and r["reason"] == "local_distinto"


def test_V4509_evento_incorrecto():
    svc, s, v = _svc_session()
    r = svc.confirm_with_hq(_obs(v), session_key="1:15:7", event_id="OTRO",
                            local_id=1, camera_id="15",
                            idempotency_key="ev")
    assert r["status"] == "provenance_mismatch" and r["reason"] == "evento_distinto"


def test_V4510_generacion_incorrecta():
    svc, s, v = _svc_session()
    r = svc.confirm_with_hq(_obs(v), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15",
                            meta={"generation": "g-otra"},
                            idempotency_key="gen")
    assert r["status"] == "provenance_mismatch" and r["reason"] == "generacion_distinta"


def test_V4513_dos_observaciones_incompatibles():
    # Dos embeddings incompatibles NO se acumulan en la misma sesion.
    from motor.core.identity_service import _Session
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0)
    a, b = _unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])
    assert s.add(_obs(a, key="a"), 0.5) is True
    assert s.add(_obs(b, key="b"), 0.5) is False
    assert s.size == 1
    # Dos personas distintas en la misma pista -> confirmacion HQ rechazada.
    person = _unit([1, 0, 0, 0])
    store = _MiniStore({"P1": [person], "P2": [_unit([0, 1, 0, 0])]})
    svc = AutonomousIdentityService(store, Config(), clock=lambda: 100.0)
    s1 = _Session(key="1:15:9", local_id=1, camera_id="15",
                  created=90.0, last=99.0, event_id="e1")
    s1.person = "P1"
    s2 = _Session(key="1:15:9", local_id=1, camera_id="15",
                  created=90.0, last=99.0, event_id="e1")
    s2.person = "P2"
    svc._sessions["1:15:9"] = [s1, s2]
    r = svc.confirm_with_hq(_obs(person), session_key="1:15:9", event_id="e1",
                            idempotency_key="amb")
    assert r["status"] == "rejected" and r["decision"] is None


def test_V4514_cambio_de_contexto_durante_procesamiento():
    svc, s, v = _svc_session()
    # La observacion llega con otra camara que la sesion de origen.
    o = _obs(v, camera_id="77")
    r = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15",
                            idempotency_key="ctx")
    assert r["status"] == "provenance_mismatch" and r["reason"] == "camara_distinta"
    assert int(getattr(svc, "hq_confirm_confirmed", 0)) == 0


# ===========================================================================
# Temporal / geometría (V4512, V4515, V4516)
# ===========================================================================

def test_V4512_contexto_temporal_desconocido(tmp_path):
    from motor.core.pipeline_contracts import FrameCandidate
    w = _real_worker(Config(), tmp_path)
    cand = FrameCandidate(
        candidate_id="hq-1", event_id="e1", local_id=1, camera_id="15",
        frame_idx=1, frame_ts=None, bucket_idx=0, quality=0.0,
        motion_ratio=0.0, priority=1)
    st, why = w._hq_temporal_state(cand, {"event_id": "e1"})
    assert st == "unknown" and why == "sin_timestamps"


def test_V4515_imagen_recortada_con_desplazamiento():
    from motor.core import geometry_map as g
    # Recorte con desplazamiento en origen (crop_offset) -> mapeo demostrable.
    tf = g.derive_transform((1920, 1080), (640, 360), mode="scale",
                            crop_offset=(100, 50))
    x1, y1, x2, y2 = tf.map_bbox((200, 150, 300, 250))
    assert abs(x1 - 33.333) < 0.01 and abs(y1 - 33.333) < 0.01
    # region de contenido recortada hacia la derecha (offset x1>0).
    tf2 = g.derive_transform((640, 360), (1920, 1080), mode="crop",
                             content_rect=(160, 0, 1760, 1080))
    bx = tf2.map_bbox((0, 0, 640, 360))
    assert bx[0] >= 160.0 and bx[2] <= 1760.0


def test_V4516_timestamps_incompatibles():
    from motor.core.temporal_correspondence import correspond_frames
    r = correspond_frames([100.0], [500.0], max_dt=10.0)
    assert r[0]["demonstrable"] is False
    assert r[0]["reason"] == "sin_correspondencia_en_tolerancia"


# ===========================================================================
# Consolidación (V4518-V4522)
# ===========================================================================

def _emb_row(vec, side=80.0, cam="15", pose="frontal", ts=100.0):
    import base64
    raw = np.asarray(vec, dtype=np.float32).tobytes()
    return {"ts": ts, "side": side, "camera_id": cam, "pose": pose,
            "emb": base64.b64encode(raw).decode("ascii")}


def _write_evidence(root, local, persons):
    import motor.consolidar_nacidos as cn
    d = os.path.join(str(root), "motor", "identity_evidence")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{local}.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "local_id": local, "persons": persons}, fh)
    cn._EVIDENCE_CACHE.clear()


def test_V4518_evidencia_interna_contradictoria(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v, other = _unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])
    _write_evidence(tmp_path, 1, {
        "S": [_emb_row(v, side=80.0), _emb_row(v, side=85.0)],
        "D": [_emb_row(v, side=80.0), _emb_row(other, side=80.0)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    # Contradiccion interna + apoyos repetidos -> NO vecino fuerte.
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        Config()) is False


def test_V4519_ficha_en_cuarentena(monkeypatch):
    import motor.core.gallery_health as gh
    a, b = _unit([1, 0, 0, 0]), _unit([0, 1, 0, 0])
    store = _MiniStore({"A": [a, a], "B": [b, b]})
    cfg = Config()
    cfg.purity_audit = True
    cfg.purity_quarantine = True
    cfg.purity_quarantine_veto = True
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0)
    monkeypatch.setattr(gh, "purity_suspect", lambda st, c, th=0.2: c == "A")
    monkeypatch.setattr(gh, "coherence", lambda st, c: 1.0)
    d = svc.decide(_obs(a, side=80.0, sharp=200.0, key="k"),
                   local_id=1, camera_id="15", session_key="1:15:1")
    assert str(d.action) == "defer" and d.reason == "purity_quarantine_veto"
    assert getattr(d, "person", None) is None


def test_V4520_fallo_comprobador_pureza_retiene(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    import motor.core.gallery_health as gh
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    _write_evidence(tmp_path, 1, {"S": [_emb_row(v)], "D": [_emb_row(v)]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    store.add("S", [v], [50.0], ["f"], sources=["test"])
    cfg = Config(); cfg.merge_impure_dst_guard = True

    def boom(*a, **k):
        raise RuntimeError("pureza no verificable")
    monkeypatch.setattr(gh, "purity_suspect", boom)
    logs = []
    ok = cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                        log=logs.append, cfg=cfg)
    assert ok is False and any("RETENIDA" in l for l in logs)


def test_V4521_coocurrencia_incompatible(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    _write_evidence(tmp_path, 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    cfg = Config(); cfg.merge_singleton_same_cam = True
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    rows = [
        {"person": "A", "camera_id": "15", "event_id": "e1", "frame_idx": 1,
         "ts": 100.0, "bbox": [0, 0, 10, 10]},
        {"person": "B", "camera_id": "15", "event_id": "e1", "frame_idx": 1,
         "ts": 100.0, "bbox": [100, 100, 110, 110]},
    ]
    pairs = cn._singleton_same_camera_pairs(store, cfg, str(tmp_path), 1,
                                            {"A", "B"}, set(), rows)
    assert ["A", "B"] not in pairs


def test_V4522_bloqueo_manual(tmp_path, monkeypatch):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    _write_evidence(tmp_path, 1, {
        "A": [_emb_row(v, side=25.0, cam="15")],
        "B": [_emb_row(v, side=25.0, cam="15")]})
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    cfg = Config(); cfg.merge_singleton_same_cam = True
    monkeypatch.setattr(cn, "_face_centroid", lambda *a, **k: v)
    never = {frozenset(("A", "B"))}
    pairs = cn._singleton_same_camera_pairs(
        store, cfg, str(tmp_path), 1, {"A", "B"}, never, [{"ts": 1.0}])
    assert ["A", "B"] not in pairs


# ===========================================================================
# Evidencias (V4523-V4525)
# ===========================================================================

def test_V4523_foto_conservada_tras_liberar_buffer(tmp_path):
    from motor.core.stream_buffer import StreamRingBuffer
    from motor.core import evidence_readback as er
    buf = StreamRingBuffer(max_seconds=1.0, max_bytes=1024 * 1024)
    buf.push(1, 100.0, b"jpegdata")
    buf.pin(1)
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    (ev_dir / "f1.jpg").write_bytes(b"jpegdata")
    buf.unpin(1)
    buf.push(2, 1000.0, b"otro")
    assert buf.get(1) is None  # el buffer lo desalojo
    res = er.readback_evidence(str(tmp_path), 1, "15", "f1")
    assert res["exists"] and res["ok"]


def test_V4524_archivo_final_y_sidecar_coherentes(tmp_path):
    from motor.core import evidence_readback as er
    from motor.stream_inference_worker import _write_evidence
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    assert _write_evidence(str(tmp_path), "1", "15", "f9", b"\xff\xd8x\xff\xd9")
    (ev_dir / "f9.jpg.json").write_text(json.dumps({"foto_id": "f9"}),
                                        encoding="utf-8")
    ok = er.readback_evidence(str(tmp_path), 1, "15", "f9",
                              sidecar_path=str(ev_dir / "f9.jpg.json"))
    assert ok["ok"] and ok["sidecar_ok"] and ok["sidecar_foto_id"] == "f9"
    # sidecar incoherente -> no ok.
    (ev_dir / "f9.jpg.json").write_text(json.dumps({"foto_id": "otro"}),
                                        encoding="utf-8")
    bad = er.readback_evidence(str(tmp_path), 1, "15", "f9",
                               sidecar_path=str(ev_dir / "f9.jpg.json"))
    assert bad["sidecar_ok"] is False and bad["ok"] is False


def test_V4525_actualizacion_posterior_mejor_foto(tmp_path):
    from motor.core import evidence_readback as er
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    ev_dir.mkdir(parents=True)
    (ev_dir / "f1.jpg").write_bytes(b"v1")
    sc = ev_dir / "f1.jpg.json"
    sc.write_text(json.dumps({"foto_id": "f1", "version": 1}),
                  encoding="utf-8")
    r1 = er.readback_evidence(str(tmp_path), 1, "15", "f1",
                              sidecar_path=str(sc))
    (ev_dir / "f1.jpg").write_bytes(b"v2-mejor-foto")
    sc.write_text(json.dumps({"foto_id": "f1", "version": 2}),
                  encoding="utf-8")
    r2 = er.readback_evidence(str(tmp_path), 1, "15", "f1",
                              sidecar_path=str(sc))
    assert r1["ok"] and r2["ok"]
    assert r1["sha256"] != r2["sha256"] and r2["size"] > r1["size"]


# ===========================================================================
# Estabilidad (V4527, V4535, V4536)
# ===========================================================================

def test_V4527_pico_de_trabajo_seguido_de_drenaje():
    from motor.audit.estabilidad import construir_series
    drained = [
        {"ts": 0, "pendientes": 2, "edad_max": 1, "entrada": 1, "salida": 1},
        {"ts": 60, "pendientes": 10, "edad_max": 5, "entrada": 9, "salida": 1},
        {"ts": 120, "pendientes": 2, "edad_max": 2, "entrada": 1, "salida": 9},
    ]
    r = construir_series(drained)
    assert r["dinamica"] == "pico_drenado"


def test_V4535_reinicio_sin_referencias_huerfanas(tmp_path):
    w = _real_worker(Config(), tmp_path)
    w._hq_identity_pending["1:15:7"] = {"created": 0.0, "deadline": 1e18,
                                        "state": "WAITING"}
    w._hq_media_pending["f1"] = {
        "local_id": 1, "camera_id": "15", "ts": 1.0,
        "session_key": "1:15:7", "person": "P", "foto_id": "f1",
        "created": 1.0}
    w._hq_frames["1:15:7"] = []
    out = w.release_temp_resources()
    assert w._hq_frames == {}
    assert w._hq_media_pending == {}
    assert "native" in out


def test_V4536_contador_concordante_con_resultado_terminal(tmp_path, monkeypatch):
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    cfg.hq_assist_max_age_s = 10.0
    w = _real_worker(cfg, tmp_path)
    fake = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["now"])
    # 1 expira, 1 se resuelve, 1 se cancela => terminal = 3, vivos = 0.
    w._hq_note_request("1:15:1", _obs([1, 0, 0, 0], side=20), "started")
    w._hq_note_request("1:15:2", _obs([1, 0, 0, 0], side=20), "started")
    w._hq_resolve_pending("1:15:2", "resolved")
    w._hq_note_request("1:15:3", _obs([1, 0, 0, 0], side=20), "started")
    fake["now"] = 1020.0
    w._hq_prune_pending()
    w._hq_note_request("1:15:4", _obs([1, 0, 0, 0], side=20), "started")
    w._hq_cancel_all("cancelled")
    term = w._hq_identity_terminal
    total_term = sum(int(v) for v in term.values())
    assert term.get("expired") == 2 and term.get("resolved") == 1
    assert term.get("cancelled") == 1
    assert total_term == 4 and len(w._hq_identity_pending) == 0


# ===========================================================================
# Configuración y monitorización (V4530, V4534)
# ===========================================================================

def test_V4530_configuracion_efectiva_on_off(tmp_path, monkeypatch):
    cfg = Config()
    # V4.6: activacion global por defecto (escalon 1 y HQ DIRECTO, sin sombra).
    assert cfg.purity_quarantine_veto is True
    assert cfg.merge_impure_dst_guard is True
    assert cfg.merge_side_moving is True
    assert cfg.hq_identity_assist is True
    assert cfg.hq_assist_require_hq_offer is True
    assert cfg.hq_assist_shadow is False
    # Override OFF por entorno (reversion global).
    monkeypatch.setenv("RF_PURITY_QUARANTINE_VETO", "0")
    monkeypatch.setenv("RF_HQ_IDENTITY_ASSIST", "0")
    monkeypatch.setenv("RF_HQ_ASSIST_SHADOW", "1")
    cfg2 = Config.from_env(str(tmp_path))
    assert cfg2.purity_quarantine_veto is False
    assert cfg2.hq_identity_assist is False
    assert cfg2.hq_assist_shadow is True
    # Override ON via .env.
    (tmp_path / ".env").write_text(
        "RF_MERGE_SINGLETON_SAME_CAM=1\n", encoding="utf-8")
    cfg3 = Config.from_env(str(tmp_path))
    assert cfg3.merge_singleton_same_cam is True


def test_V4534_monitorizacion_generaciones_distintas(tmp_path):
    from motor.audit import monitor_v45 as mv
    out = str(tmp_path / "m.jsonl")
    now = 2000000.0
    for ts, gen, pend in ((now - 120, "g1", 5), (now - 60, "g1", 3),
                          (now - 30, "g2", 7)):
        muestra = {"ts": ts, "ts_utc": mv._iso(ts), "instancia": "x",
                   "sha": "abc", "establecimientos": {
                       "1": {"generacion": gen, "metricas": {
                           "pendientes": pend}}}}
        mv.persistir_muestra(out, muestra, retention_h=72, now=now)
    rep = mv.resumen(out, horas=24, now=now)
    gens = rep["por_generacion"]
    assert set(gens) == {"1:g1", "1:g2"}
    # No se suman contadores absolutos entre generaciones.
    assert gens["1:g1"]["muestras"] == 2
    assert gens["1:g2"]["muestras"] == 1
    assert gens["1:g1"]["pendientes_ult"] == 3
    assert gens["1:g2"]["pendientes_ult"] == 7


def test_F10_retencion_acotada_monitor(tmp_path):
    from motor.audit import monitor_v45 as mv
    out = str(tmp_path / "m.jsonl")
    now = 5000000.0
    vieja = {"ts": now - 80 * 3600, "instancia": "x",
             "establecimientos": {}}
    nueva = {"ts": now, "instancia": "x", "establecimientos": {}}
    mv.persistir_muestra(out, vieja, retention_h=72, now=now - 80 * 3600)
    mv.persistir_muestra(out, nueva, retention_h=72, now=now)
    ms = mv.leer_muestras(out, horas=72, now=now)
    assert len(ms) == 1 and ms[0]["ts"] == now


def test_F10_muestra_sin_datos_sensibles(tmp_path, monkeypatch):
    from motor.audit import monitor_v45 as mv
    from motor.audit import capture_baseline as cb
    monkeypatch.setattr(cb, "ejecutar_captura", lambda **k: {
        "ts": 123.0, "version": 1, "coste_colecta_s": 0.01,
        "resumen": {"camaras_configuradas": 3},
        "proceso": {"psi": {}},
        "establecimientos": {"1": {
            "presente": True, "modo": "x", "generacion": "g1",
            "transcurrido_s": 10, "reinicio": False, "salud": {},
            "metricas": {"pendientes": 2}, "metricas_incremento": {},
            "camaras": {"15": {"presente": True, "incrementos": {}}}}},
    })
    m = mv.construir_muestra(str(tmp_path))
    txt = json.dumps(m, ensure_ascii=True).lower()
    for prohibido in ("password", "secret", "token", "bearer", "embedding",
                      "face_enc", ".jpg"):
        assert prohibido not in txt
    assert m["establecimientos"]["1"]["generacion"] == "g1"


# ===========================================================================
# Smoke de despliegue (V4531, V4532, V4533) con binarios simulados
# ===========================================================================

_SMOKE = os.path.join(os.path.dirname(__file__), "..", "..",
                      "deploy", "smoke_v44.sh")


def _prep_smoke(tmp_path, *, mast_sha="aaa", mail_sha="aaa",
                active_local="", active_mail="", ssh_fail=False,
                standby=False):
    root = tmp_path / "repo"
    (root / "deploy").mkdir(parents=True)
    shutil.copy(_SMOKE, root / "deploy" / "smoke_v44.sh")
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(root), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=a@b",
                    "-c", "user.name=a", "commit", "-q", "-m", "init"],
                   check=True)
    real_sha = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"]).decode().strip()
    if mast_sha == "aaa":
        mast_sha = real_sha
    if mail_sha == "aaa":
        mail_sha = real_sha
    (root / ".env").write_text(
        "RF_PROD_HOST=h\nRF_PROD_SSH_USER=root\nRF_PROD_SSH_PASS=x\n"
        "RF_PROD_PATH=/tmp/p\n", encoding="utf-8")
    binp = tmp_path / "bin"
    binp.mkdir()
    (binp / "systemctl").write_text(f"""#!/bin/sh
cmd="$1"; shift
case "$cmd" in
  is-enabled)
    if [ "$1" = "rf-capturador" ] && [ "{'1' if standby else '0'}" = 1 ]; then
      echo disabled; else echo enabled; fi ;;
  is-active)
    case ",{active_local}," in *",$1,"*) echo active;; *) echo inactive;; esac ;;
  *) echo ok ;;
esac
""", encoding="utf-8")
    (binp / "sshpass").write_text('#!/bin/sh\nshift 2\nexec ssh "$@"\n',
                                   encoding="utf-8")
    (binp / "ssh").write_text(f"""#!/bin/sh
if [ "{'1' if ssh_fail else '0'}" = 1 ]; then exit 255; fi
cmd="$*"
case "$cmd" in
  *rev-parse*) echo "{mail_sha}" ;;
  # V4.12: captura REAL en mail (smoke): estado fresco y con latido.
  *inference_heartbeat_age_s*) echo '{{"age_s": 1.0, "hb_s": 0.5, "cams": 5, "stopping": false}}' ;;
  *is-active*)
    s=$(printf '%s' "$cmd" | sed -n "s/.*is-active '\\([^']*\\)'.*/\\1/p")
    if [ -z "$s" ]; then
      s=$(printf '%s' "$cmd" | sed -n 's/.*is-active \\([^ ]*\\).*/\\1/p')
    fi
    case ",{active_mail}," in *",$s,"*) echo active;; *) echo inactive;; esac ;;
esac
""", encoding="utf-8")
    for p in ("systemctl", "sshpass", "ssh"):
        os.chmod(binp / p, 0o755)
    env = dict(os.environ)
    env["PATH"] = f"{binp}:{env['PATH']}"
    return root, env


def _run_smoke(root, env):
    return subprocess.run(
        ["bash", str(root / "deploy" / "smoke_v44.sh")],
        env=env, capture_output=True, text=True)


def _all_required_local():
    return ("rf-capturador,rf-detector,rf-clasificador,"
            "rf-clasificador-serve,rf-photo,rf-pipeline,rf-live,"
            "rf-vinculador,rf-v45-metrics.timer")


def _all_required_mail():
    return ("rf-stream,rf-stream-viavalentia,rf-clasificador,"
            "rf-photo,rf-live,rf-v45-metrics.timer")


def test_V4531_smoke_detecta_motor_detenido(tmp_path):
    root, env = _prep_smoke(
        tmp_path, active_local=_all_required_local().replace(",rf-live", ""),
        active_mail=_all_required_mail())
    r = _run_smoke(root, env)
    assert r.returncode != 0
    assert "inactivo" in (r.stdout + r.stderr)


def test_V4532_smoke_detecta_sha_incorrecto(tmp_path):
    root, env = _prep_smoke(
        tmp_path, mail_sha="0" * 40,
        active_local=_all_required_local(),
        active_mail=_all_required_mail())
    r = _run_smoke(root, env)
    assert r.returncode != 0


def test_V4533_smoke_detecta_host_no_verificable(tmp_path):
    root, env = _prep_smoke(
        tmp_path, ssh_fail=True, active_local=_all_required_local(),
        active_mail=_all_required_mail())
    r = _run_smoke(root, env)
    assert r.returncode != 0
    assert "inaccesible" in (r.stdout + r.stderr) or "FAIL" in r.stdout


def test_smoke_ok_cuando_todo_correcto(tmp_path):
    root, env = _prep_smoke(
        tmp_path, active_local=_all_required_local(),
        active_mail=_all_required_mail())
    r = _run_smoke(root, env)
    assert r.returncode == 0, r.stdout + r.stderr


# ===========================================================================
# F06 — flujo real de evidencia con disco aislado
# ===========================================================================

def test_F06_flujo_evidencia_original_conservado(tmp_path):
    from motor.core import evidence_readback as er
    from motor.stream_inference_worker import _write_evidence
    payload = b"\xff\xd8FOTO-SINTETICA\xff\xd9"
    assert _write_evidence(str(tmp_path), "1", "15", "fid1", payload)
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    sc = ev_dir / "fid1.jpg.json"
    sc.write_text(json.dumps({"foto_id": "fid1", "evidence_version": 2}),
                  encoding="utf-8")
    # Releer desde disco (tras liberar cualquier buffer en memoria).
    res = er.readback_evidence(str(tmp_path), 1, "15", "fid1",
                               sidecar_path=str(sc))
    assert res["ok"] and res["size"] == len(payload)
    assert (ev_dir / "fid1.jpg").read_bytes() == payload
