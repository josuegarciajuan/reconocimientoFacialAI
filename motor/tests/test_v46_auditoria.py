"""RF V4.6 — pruebas de auditoria A01-A13 y correcciones F02-F11.

Material sintetico en directorios temporales. Se ejercitan componentes reales
(worker, servicio de identidad, sink, publicador en disco, monitorizacion,
scripts de despliegue/smoke) sin mocks del componente que se demuestra.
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
    AutonomousIdentityService, Observation, _Session, REINFORCE)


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
         camera_id="15", event_id="e1", generation="g1"):
    return Observation(embedding=_unit(vec), sharpness=float(sharp),
                       det_score=float(det), face_side=float(side),
                       ts=float(ts), key=str(key), pose="frontal",
                       camera_id=camera_id, event_id=event_id,
                       generation=generation)


def _svc_session(vec=None, store=None, cfg=None, ledger=None, session_key="1:15:7"):
    v = _unit(vec if vec is not None else [1, 0, 0, 0])
    store = store or _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(store, cfg or Config(),
                                    clock=lambda: 100.0,
                                    hq_ledger_path=ledger)
    s = _Session(key=session_key, local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions[session_key] = [s]
    return svc, s, v


def _real_worker(cfg=None, tmp_path=None, sink=None, identity=None):
    from motor.stream_inference_worker import InferenceWorker
    return InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {}),
        supervisor=None, buffer_for=lambda *a: None,
        release=lambda *a: None, store=None, cfg=cfg or Config(), sink=sink,
        identity=identity,
        review_root=str(tmp_path) if tmp_path else None, local_id=1,
        generation="g1")


# ===========================================================================
# A01 / F02 — marcador de despliegue y forzado ante OLD == NEW
# ===========================================================================

def test_A01_F02_marcador_deploy_fuerza_reinicio(tmp_path):
    marker = tmp_path / "marcador"
    script = ("set -e; . ./deploy/rf_deploy_marker.sh; "
              "rf_marker_set ojos aaa111 123456; "
              "echo SHA=$(rf_marker_get ojos sha); "
              "echo TS=$(rf_marker_get ojos ts); "
              "echo STALE=$(rf_deploy_stale aaa111 bbb222); "
              "echo STALE0=$(rf_deploy_stale bbb222 bbb222); "
              "echo FORCE0=$(rf_deploy_force_all_needed bbb222 bbb222 0 1); "
              "echo FORCE1=$(rf_deploy_force_all_needed aaa111 bbb222 0 1); "
              "echo FORCE2=$(rf_deploy_force_all_needed aaa111 bbb222 1 1); "
              "echo FORCE3=$(rf_deploy_force_all_needed aaa111 bbb222 1 0); "
              "echo FORCE4=$(rf_deploy_force_all_needed '' bbb222 1 0)")
    env = dict(os.environ, RF_DEPLOY_MARKER_DIR=str(marker))
    r = subprocess.run(["bash", "-c", script], cwd=os.getcwd(), env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = dict(line.split("=", 1) for line in r.stdout.strip().splitlines())
    assert out["SHA"] == "aaa111"
    assert int(out["TS"]) > 0
    assert out["STALE"] == "1" and out["STALE0"] == "0"
    assert out["FORCE0"] == "0"
    # Marcador antiguo + sin diff fiable -> reiniciar todos los activos.
    assert out["FORCE1"] == "1"
    assert out["FORCE4"] == "1"
    # Con diff utilizable no se fuerza todo, se usan los servicios afectados.
    assert out["FORCE2"] == "0"
    # Marcador no valido como commit -> se fuerza.
    assert out["FORCE3"] == "1"
    # Los scripts reales dependen del marcador y no solo de OLD..NEW.
    prod = open("deploy/deploy_prod.sh", encoding="utf-8").read()
    ojos = open("deploy/ojos/deploy_ojos.sh", encoding="utf-8").read()
    smoke = open("deploy/smoke_v44.sh", encoding="utf-8").read()
    for txt in (prod, ojos):
        assert "rf_deploy_marker.sh" in txt
        assert "rf_marker_set" in txt and "rf_deploy_force_all_needed" in txt
    assert "marcador_despliegue" in smoke


# ===========================================================================
# A02 / F10 — monitorizacion real del pipeline clasico (ojos)
# ===========================================================================

def test_A02_F10_monitorizacion_pipeline_clasico_real(tmp_path, monkeypatch):
    from motor.core import capture_metrics as cm
    (tmp_path / "ws.php").write_text("<?php", encoding="utf-8")
    monkeypatch.setattr(cm, "_systemctl_activos", lambda s: [
        "rf-capturador", "rf-detector", "rf-clasificador",
        "rf-clasificador-serve"])
    monkeypatch.setattr(cm, "_start_epoch_min", lambda s: 1000.0)
    monkeypatch.setattr(cm, "metricas_clasico_php", lambda ruta, local, **k: {
        "fotos": 12, "personas": 3, "estancias": 5, "avistamientos": 7,
        "ultima_foto_epoch": 1999.0})

    class _R:
        def __init__(self, out):
            self.stdout = out
    monkeypatch.setattr(cm.subprocess, "run", lambda *a, **k: _R(
        json.dumps([{"cam": "15", "local_id": 1}, {"cam": "16"}])))
    st = cm.descubrir_estado_clasico(str(tmp_path), "1", permitir_php=True)
    assert st and st["mode"] == "classic"
    assert st["generation"].startswith("clasico:")
    assert len(st["cameras"]) == 2
    snap = cm.normalizar_snapshot(st, "1")
    assert snap["presente"] is True and snap["modo"] == "classic"
    assert snap["generacion"].startswith("clasico:")
    assert snap["camaras"]["15"]["presente"] is True
    assert snap["contadores"]["classic.fotos"] == 12
    met = cm.resumen_metricas(snap["contadores"])
    assert met["clasico_fotos"] == 12 and met["clasico_personas"] == 3
    assert met["eventos_abiertos"] == 5
    # RecolectorCaptura usa el estado clasico cuando no hay stream_status.
    monkeypatch.setattr(cm, "descubrir_estado_clasico",
                        lambda ruta, local, **k: st)
    monkeypatch.setattr(cm, "cargar_estados", lambda *a, **k: {})
    monkeypatch.setattr(cm, "cargar_camaras_configuradas", lambda *a, **k: {
        "1": {"15": {"camera_id": "15", "local_id": "1", "nombre": "a"},
              "16": {"camera_id": "16", "local_id": "1", "nombre": "b"}}})
    rec = cm.RecolectorCaptura(str(tmp_path), interval_s=10.0)
    inf = rec.recolectar(ahora=time.time())
    est = inf["establecimientos"]["1"]
    assert est["presente"] is True and est["generacion"]
    assert est["metricas"]["clasico_fotos"] == 12
    assert sum(1 for c in est["camaras"].values() if c["presente"]) == 2


# ===========================================================================
# A03 / F10 — campos ampliados, stats() y resumen por intervalos
# ===========================================================================

def test_A03_F10_campos_monitorizacion_stats_y_resumen(tmp_path, monkeypatch):
    from motor.audit import monitor_v45 as mv
    from motor.audit import capture_baseline as cb
    info = {
        "ts": 1000.0, "version": 1, "coste_colecta_s": 0.01,
        "resumen": {"camaras_configuradas": 2},
        "proceso": {"rf_stream": {"cpu_pct_intervalo": 4.2, "rss_kb": 1000,
                                  "procesos": 1, "pids": [1]},
                     "psi": {"cpu": {"some": {"avg10": 1.0}}}},
        "establecimientos": {"1": {
            "presente": True, "modo": "authority", "generacion": "g1",
            "transcurrido_s": 10, "reinicio": False, "salud": {},
            "metricas": {"hq_assist_requests": 3, "hq_assist_confirmed": 1,
                         "clasico_fotos": 8},
            "metricas_incremento": {"hq_assist_requests": 1},
            "motivos_rechazo": {"discard": {"low": 1}},
            "medidores": {
                "pendientes": 2, "edad_max_cola_s": 1.5, "diferidos": 1,
                "caducados": 4, "duplicados": 2, "fallos_persistencia": 0,
                "evidencias_escritas": 9, "readback_ok": 5, "readback_fail": 0,
                "gobernador": {"estado": "NORMAL"}, "spool": {"pending": 1},
            },
            "consumo_etapas": {"latency_s": {"mean": 0.2}},
            "camaras": {"15": {"presente": True, "incrementos": {},
                               "medidores": {}}},
            "flags_efectivos": {"RF_HQ_ASSIST_SHADOW": {"value": False}},
            "sha_proceso": "abc", "started_epoch": 900.0,
        }},
    }
    monkeypatch.setattr(cb, "ejecutar_captura", lambda **k: info)
    m = mv.construir_muestra(str(tmp_path))
    est = m["establecimientos"]["1"]
    for k in ("pendientes", "edad_max_cola_s", "diferidos", "caducados",
              "duplicados", "fallos_persistencia", "latencias",
              "gobernador", "spool", "readback_ok", "readback_fail",
              "flags_efectivos", "camaras_configuradas", "camaras_presentes"):
        assert k in est, k
    assert est["camaras_presentes"] == 1
    for k in ("cpu", "memoria", "psi", "disco", "fusiones_retenidas",
              "flags_referencia"):
        assert k in m, k
    # Escritura + resumen por intervalos y tendencia de colas.
    out = str(tmp_path / "m.jsonl")
    now = 9_000_000.0
    for i, (ts, gen, pend) in enumerate((
            (now - 3600, "g1", 1), (now - 120, "g1", 5), (now - 60, "g1", 3))):
        muestra = {"ts": ts, "instancia": "x", "sha": "abc",
                   "establecimientos": {"1": {
                       "generacion": gen, "pendientes": pend,
                       "camaras": {"15": {"presente": True}},
                       "metricas": {"hq_assist_requests": i}}}}
        mv.persistir_muestra(out, muestra, retention_h=72, now=now)
    rep = mv.resumen(out, horas=24, now=now)
    for h in ("0.25", "0.5", "1.0", "3.0", "6.0", "24.0", "72.0"):
        assert h in rep["intervalos"]
    g = rep["por_generacion"]["1:g1"]
    assert g["camaras_presentes"] == 1
    assert g["tendencia_cola"] == "creciente"  # 1 -> 5 (ultima ventana)
    assert g["delta_metricas"].get("hq_assist_requests") == 2
    assert "tendencia_colas" in rep
    # stats() exporta contadores nuevos (worker + identidad).
    w = _real_worker(Config(), tmp_path)
    st = w.stats()
    assert "shadow_proposed" in st["hq_assist"]
    assert "temporal_states" in st["hq_assist"]
    assert "identity_wait_terminal" in st["hq_assist"]
    assert st["evidence_readback"] == {"ok": 0, "fail": 0, "last_fail": {}}
    svc, _, _ = _svc_session()
    ist = svc.stats()
    for k in ("hq_confirm_confirmed", "hq_confirm_duplicates",
              "hq_confirm_ambiguous", "hq_confirm_terminal_error"):
        assert k in ist


# ===========================================================================
# A04 / F03 — asistencia HQ DIRECTA (sin sombra) y rejection por temporal
# ===========================================================================

def test_A04_F03_shadow_off_y_aplicacion_directa(tmp_path):
    cfg = Config()
    assert cfg.hq_assist_shadow is False
    # Sombra retirada: la rama productiva NO consulta el flag.
    src = open("motor/stream_inference_worker.py", encoding="utf-8").read()
    bloque = src[src.index("if isinstance(hq_confirm, dict):"):
                 src.index("else:\n                # V4.4 U03.03")]
    assert "hq_assist_shadow" not in bloque
    assert "release_hq_confirmation" in src


def test_A05_F04_temporal_unknown_rechaza_confirmacion():
    svc, s, v = _svc_session()
    o = _obs(v)
    r = svc.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1,
        camera_id="15", meta={"temporal": "unknown"},
        idempotency_key="t-unk")
    assert r["status"] == "provenance_mismatch"
    assert r["reason"] == "temporal_unknown"
    assert r.get("decision") is None
    assert int(svc.hq_confirm_temporal_rejected) == 1
    r2 = svc.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1,
        camera_id="15", meta={"temporal": "incompatible"},
        idempotency_key="t-inc")
    assert r2["status"] == "provenance_mismatch"
    assert s.person == "P1"


def test_A05_F04_temporal_solo_par_no_demuestra(tmp_path):
    from motor.core.pipeline_contracts import FrameCandidate
    w = _real_worker(Config(), tmp_path)
    cand = FrameCandidate(candidate_id="hq-1", event_id="e1", local_id=1,
                          camera_id="15", frame_idx=1, frame_ts=100.0,
                          bucket_idx=0, quality=0.0, motion_ratio=0.0,
                          priority=1)
    st, why = w._hq_temporal_state(cand, {"event_id": "e1", "ts": 100.0})
    assert st == "unknown" and why
    # Imagen reciente sin correspondencia historica -> unknown.
    st2, why2 = w._hq_temporal_state(cand, {
        "event_id": "e1", "ts": 100.0, "frame_id": "f", "frame_bytes": 10,
        "frame_retrievable": False, "clock_domain": "captura"})
    assert st2 == "unknown" and why2
    # Reloj desconocido -> unknown.
    st3, _ = w._hq_temporal_state(cand, {
        "event_id": "e1", "ts": 100.0, "frame_id": "f", "frame_bytes": 10,
        "frame_retrievable": True, "clock_domain": "desconocido"})
    assert st3 == "unknown"
    # V4.7 B02: auto-declaracion sin fuente real NO demuestra.
    st4a, _ = w._hq_temporal_state(cand, {
        "event_id": "e1", "ts": 100.0, "frame_id": "f", "frame_bytes": 10,
        "frame_sha256": "abc", "frame_retrievable": True,
        "clock_domain": "captura"})
    assert st4a == "unknown"
    # Demostrado con trazabilidad REAL (resolver recupera el fotograma).
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "abc", "size": 10, "ts": 100.0,
        "clock_domain": "captura"}
    st4, _ = w._hq_temporal_state(cand, {
        "event_id": "e1", "ts": 100.0, "frame_id": "f", "frame_bytes": 10,
        "frame_sha256": "abc", "frame_retrievable": True,
        "clock_domain": "captura"})
    assert st4 == "demonstrated"
    # Timestamp repetido/incompatible se rechaza.
    st5, _ = w._hq_temporal_state(cand, {
        "event_id": "e1", "ts": 500.0, "frame_id": "f", "frame_bytes": 10,
        "frame_retrievable": True, "clock_domain": "captura"})
    assert st5 == "incompatible"


# ===========================================================================
# A06 / F05 — procedencia estricta en la ruta productiva y cierre de sesion
# ===========================================================================

def test_A06_F05_worker_aporta_metadatos_completos(tmp_path, monkeypatch):
    from motor.stream_inference_worker import InferenceWorker
    from motor.core.pipeline_contracts import FrameCandidate
    v = _unit([1, 0, 0, 0])
    store = _MiniStore({"P1": [v]})
    captured = {}

    class _SpyProxy:
        """Envuelve el servicio real y captura los kwargs de confirm_with_hq."""
        def __init__(self, inner):
            self._inner = inner
        def __getattr__(self, name):
            return getattr(self._inner, name)
        def prescore(self, *a, **k):
            return None
        def confirm_with_hq(self, obs, **kw):
            captured["meta"] = kw.get("meta")
            captured["obs"] = obs
            return {"status": "rejected", "person": None, "decision": None}

    inner = AutonomousIdentityService(
        store, Config(), clock=lambda: 100.0,
        hq_ledger_path=str(tmp_path / "ledger.json"))
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    inner._sessions["1:15:7"] = [s]
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    w = _real_worker(cfg, tmp_path, identity=_SpyProxy(inner))
    # V4.7 B02: fuente real de correspondencia temporal.
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "abc", "size": 1000, "ts": 100.0,
        "clock_domain": "captura"}
    import motor.stream_inference_worker as siw
    face = SimpleNamespace(embedding=v, bbox=(100, 100, 300, 300),
                           det_score=0.99, pose=None)
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    cand = FrameCandidate(candidate_id="hq-15-1", event_id="e1", local_id=1,
                          camera_id="15", frame_idx=1_000_001, frame_ts=100.0,
                          bucket_idx=0, quality=0.0, motion_ratio=0.0,
                          priority=2, source="hq_confirm",
                          hq_context={})
    ctx = {
        "event_id": "e1", "session_key": "1:15:7", "ts": 100.0,
        "frame_id": "orig-1", "frame_bytes": 1000, "frame_sha256": "abc",
        "frame_retrievable": True, "clock_domain": "captura",
        "hq_active": True, "camera_id": "15",
    }
    monkeypatch.setattr(siw, "face_sharpness", lambda *a, **k: 200.0,
                        raising=False)
    w._handle(cand, img, face, 0, hq_confirm=ctx)
    meta = captured.get("meta")
    assert meta is not None
    assert meta["require_complete"] is True
    assert meta["track_key"] == "1:15:7"
    assert meta["session_closed"] is False
    assert meta["event_ts"] == 100.0
    assert meta["generation"] == "g1"
    assert meta["temporal"] == "demonstrated"
    assert captured["obs"].event_id == "e1"
    assert captured["obs"].generation == "g1"


def test_A06_F05_procedencia_incompleta_y_cierre(tmp_path):
    svc, s, v = _svc_session()
    o = _obs(v)
    r = svc.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1, camera_id="15",
        meta={"require_complete": True, "event_id": "e1",
              "session_closed": False, "generation": "g1",
              "temporal": "demonstrated"},
        idempotency_key="inc")
    assert r["status"] == "provenance_mismatch"
    assert r["reason"] == "contexto_incompleto"
    # Sesion cerrada -> rechazo y callback de cancelacion de espera HQ.
    cancelados = []
    svc.on_session_closed = lambda sk: cancelados.append(sk)
    s.closed = True
    r2 = svc.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1, camera_id="15",
        meta={"track_key": "1:15:7", "event_ts": 100.0,
              "session_closed": False, "generation": "g1",
              "temporal": "demonstrated", "require_complete": True},
        idempotency_key="cerr")
    assert r2["status"] == "provenance_mismatch"
    assert r2["reason"] == "sesion_cerrada"
    svc.close("1:15:7")
    assert cancelados == ["1:15:7"]
    # El worker cablea el cierre -> espera HQ cancelada de forma terminal.
    w = _real_worker(Config(), tmp_path)
    w._hq_identity_pending["1:15:9"] = {"created": 0.0, "deadline": 1e18,
                                        "state": "WAITING"}
    w.identity.on_session_closed = lambda sk: w._hq_resolve_pending(sk, "cancelled")
    w.identity.on_session_closed("1:15:9")
    assert "1:15:9" not in w._hq_identity_pending
    assert int(w._hq_identity_terminal.get("cancelled", 0)) >= 1


# ===========================================================================
# A07 / F06 — ambiguedad y ranking alternativo
# ===========================================================================

def test_A07_F06_ambiguedad_ranking_alternativo():
    v0 = _unit([1, 0, 0, 0])
    # 1) Dos identidades con embeddings identicos -> empate.
    svc, s, v = _svc_session(vec=v0, store=_MiniStore({
        "P1": [v0], "P2": [v0]}))
    r = svc.confirm_with_hq(_obs(v0), session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15",
                            idempotency_key="amb1")
    assert r["status"] == "ambiguous" and r["decision"] is None
    # 2) Casi empatadas (margen insuficiente).
    svc2, s2, _ = _svc_session(vec=v0, store=_MiniStore({
        "P1": [v0], "P2": [_unit([1, 0.05, 0, 0])]}))
    r2 = svc2.confirm_with_hq(_obs(v0), session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="amb2")
    assert r2["status"] == "ambiguous"
    # 3) Segunda identidad plausible por encima del umbral.
    svc3, s3, _ = _svc_session(vec=v0, store=_MiniStore({
        "P1": [v0], "P2": [_unit([1, 0.5, 0, 0])]}))
    r3 = svc3.confirm_with_hq(_obs(v0), session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="amb3")
    assert r3["status"] == "ambiguous"
    # 4) Alternativa claramente distinta -> confirma.
    svc4, s4, _ = _svc_session(vec=v0, store=_MiniStore({
        "P1": [v0], "P2": [_unit([0, 1, 0, 0])]}))
    r4 = svc4.confirm_with_hq(_obs(v0), session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="amb4")
    assert r4["status"] == "confirmed" and r4["decision"] is not None


# ===========================================================================
# A08 / F07 — consolidaciones: apoyos independientes y contradicciones
# ===========================================================================

def _emb_row(vec, side=80.0, cam="15", pose="frontal", ts=100.0):
    import base64
    raw = np.asarray(vec, dtype=np.float32).tobytes()
    return {"ts": ts, "side": side, "camera_id": cam, "pose": pose,
            "emb": base64.b64encode(raw).decode("ascii")}


def _write_ev(root, persons):
    d = os.path.join(str(root), "motor", "identity_evidence")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "1.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "local_id": 1, "persons": persons}, fh)
    import motor.consolidar_nacidos as cn
    cn._EVIDENCE_CACHE.clear()


def test_A08_F07_apoyos_independientes_y_contradicciones(tmp_path):
    import motor.consolidar_nacidos as cn
    from motor.core.store import FaceStore
    v = _unit([1, 0, 0, 0])
    other = _unit([0, 1, 0, 0])
    va, vb = _unit([1, 0.05, 0, 0]), _unit([1, -0.05, 0, 0])
    store = FaceStore(str(tmp_path / "face_enc_v2"))
    store.add("D", [v], [50.0], ["f"], sources=["test"])
    cfg = Config()
    # Dos src independientes contra UNA fila dst compatible + UNA contradictoria
    # -> retiene (la fila contradictoria del destino bloquea aunque no haya otra
    # identidad en la galeria).
    _write_ev(tmp_path, {
        "S": [_emb_row(va), _emb_row(vb)],
        "D": [_emb_row(v), _emb_row(other)]})
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        cfg) is False
    # Contradiccion interna en destino: dos filas compatibles con un src cada
    # una pero mutuamente incompatibles -> retiene.
    w = other
    sa, sb = _unit([1, 0.05, 0, 0]), _unit([0, 1.05, 0, 0])
    _write_ev(tmp_path, {
        "S": [_emb_row(sa), _emb_row(sb)],
        "D": [_emb_row(v), _emb_row(w)]})
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        cfg) is False
    # Un solo apoyo -> retiene.
    _write_ev(tmp_path, {
        "S": [_emb_row(va)],
        "D": [_emb_row(v), _emb_row(other)]})
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        cfg) is False
    # Positivo: dos src independientes y dos dst independientes compatibles.
    vd = _unit([1, 0.06, 0, 0])
    _write_ev(tmp_path, {
        "S": [_emb_row(va), _emb_row(vb)],
        "D": [_emb_row(v), _emb_row(vd)]})
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        cfg) is True
    # Operacion repetida: idempotente.
    assert cn._strong_neighbor_evidence(store, str(tmp_path), 1, "S", "D",
                                        cfg) is True
    # Error del comprobador / bloqueo manual / coocurrencia ya cubiertos por
    # V4520-V4522; error aqui -> retiene (evidencia insuficiente).
    import motor.core.gallery_health as gh
    orig = gh.purity_suspect
    try:
        _write_ev(tmp_path, {"S": [_emb_row(va)], "D": [_emb_row(v)]})
        gh.purity_suspect = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("boom"))
        store.add("S", [v], [50.0], ["f"], sources=["test"])
        logs = []
        assert cn._merge_pair(str(tmp_path), 1, store, "S", "D",
                              log=logs.append, cfg=cfg) is False
        assert any("RETENIDA" in l for l in logs)
    finally:
        gh.purity_suspect = orig


# ===========================================================================
# A09 / F03 — idempotencia durable HQ y secuencias A-D con sink real
# ===========================================================================

def _e2e_worker(tmp_path, ledger_name="hq_ledger.json", publisher=None,
                sink_ledger=None):
    from motor.local_publication_sink import PublicationSink
    from motor.stream_inference_worker import file_publisher
    root = tmp_path
    store = _MiniStore({"P1": [_unit([1, 0, 0, 0])]})
    ledger = str(tmp_path / ledger_name)
    identity = AutonomousIdentityService(
        store, Config(), clock=lambda: 100.0, hq_ledger_path=ledger)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    identity._sessions["1:15:7"] = [s]
    pub = publisher or file_publisher(str(root))
    sink = PublicationSink(str(sink_ledger or (tmp_path / "sink.jsonl")),
                           pub, "g1")
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    w = _real_worker(cfg, root, sink=sink, identity=identity)
    return w, identity, sink, s


def _hq_ctx(event_ts=100.0):
    return {
        "event_id": "e1", "session_key": "1:15:7", "ts": event_ts,
        "frame_id": "orig-1", "frame_bytes": 1000,
        "frame_retrievable": True, "clock_domain": "captura",
        "hq_active": True, "camera_id": "15",
    }


def _apply_ctx(foto_key):
    return {
        "event_id": "e1", "session_key": "1:15:7", "camera_id": "15",
        "local_id": 1, "ts": 100.0, "frame_idx": 1_000_001,
        "rep_key": foto_key, "crop": b"\xff\xd8crop\xff\xd9",
        "frame": b"\xff\xd8frame\xff\xd9", "bbox": [1, 1, 10, 10],
        "side": 120.0, "sharpness": 300.0, "det_score": 0.99,
        "source": "hq_confirm", "hq_idem_key": "e1:1000001:1:15:7",
        "pose": "frontal",
    }


def test_A09_F03_idempotencia_durable_entre_reinicios(tmp_path):
    v = _unit([1, 0, 0, 0])
    ledger = str(tmp_path / "hq_ledger.json")
    svc, s, _ = _svc_session(vec=v, ledger=ledger)
    o = _obs(v)
    r1 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             local_id=1, camera_id="15",
                             idempotency_key="kDup")
    assert r1["status"] == "confirmed"
    assert svc.release_hq_confirmation("kDup", applied=True)["state"] == "applied"
    # Reinicio: nuevo servicio con el MISMO ledger durable.
    svc2, s2, _ = _svc_session(vec=v, ledger=ledger)
    r2 = svc2.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="kDup")
    assert r2["status"] == "duplicate"
    # Pendiente (caida antes del ACK) -> recuperable tras reinicio.
    r3 = svc2.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="kPend")
    assert r3["status"] == "confirmed"
    svc3, s3, _ = _svc_session(vec=v, ledger=ledger)
    r4 = svc3.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key="kPend")
    assert r4["status"] == "confirmed"


def test_A09_F03_secuencias_AB_con_sink_real(tmp_path):
    v = _unit([1, 0, 0, 0])
    efectos = []

    def pub(dec):
        efectos.append(dec["key"])
        if len(efectos) == 1:
            raise RuntimeError("fallo escritor")
    w, ident, sink, s = _e2e_worker(tmp_path, publisher=pub)
    o = _obs(v, side=140.0, sharp=400.0)
    # Secuencia B: fallo de escritura -> sin confirmacion ficticia -> reintento.
    r1 = ident.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1, camera_id="15",
        meta={"temporal": "demonstrated", "track_key": "1:15:7",
              "event_ts": 100.0, "session_closed": False, "generation": "g1",
              "require_complete": True},
        idempotency_key="e1:1000001:1:15:7")
    assert r1["status"] == "confirmed" and r1["decision"] is not None
    st = w._apply_decision(r1["decision"], _apply_ctx("pub1"))
    assert st == "error"
    assert ident.hq_confirm_confirmed == 0
    # Reintento: la clave se libero -> reevalua y ahora aplica una sola vez.
    r2 = ident.confirm_with_hq(
        o, session_key="1:15:7", event_id="e1", local_id=1, camera_id="15",
        meta={"temporal": "demonstrated", "track_key": "1:15:7",
              "event_ts": 100.0, "session_closed": False, "generation": "g1",
              "require_complete": True},
        idempotency_key="e1:1000001:1:15:7")
    assert r2["status"] == "confirmed"
    st2 = w._apply_decision(r2["decision"], _apply_ctx("pub1"))
    assert st2 == "applied"
    assert efectos == ["pub1", "pub1"]
    assert ident.hq_confirm_confirmed == 1
    assert sink.applied == 1


def test_A09_F03_secuencia_C_reinicio_sin_duplicado(tmp_path):
    v = _unit([1, 0, 0, 0])
    hechos = tmp_path / "side_effects"
    hechos.mkdir()

    def pub_crash(dec):
        p = hechos / dec["key"]
        if not p.exists():
            p.write_text("hecho", encoding="utf-8")
        raise RuntimeError("caida antes del ACK")

    w, ident, sink, s = _e2e_worker(tmp_path, publisher=pub_crash,
                                    sink_ledger=tmp_path / "sinkC.jsonl")
    o = _obs(v, side=140.0, sharp=400.0)
    meta = {"temporal": "demonstrated", "track_key": "1:15:7",
            "event_ts": 100.0, "session_closed": False, "generation": "g1",
            "require_complete": True}
    r1 = ident.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                               local_id=1, camera_id="15", meta=meta,
                               idempotency_key="e1:1000001:1:15:7")
    st = w._apply_decision(r1["decision"], _apply_ctx("pubC"))
    assert st == "error"
    # Reconstruir worker/sink/servicio (reinicio) con los mismos ledgers.
    def pub_ok(dec):
        p = hechos / dec["key"]
        if not p.exists():
            p.write_text("hecho", encoding="utf-8")

    w2, ident2, sink2, s2 = _e2e_worker(
        tmp_path, publisher=pub_ok, sink_ledger=tmp_path / "sinkC.jsonl")
    r2 = ident2.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                                local_id=1, camera_id="15", meta=meta,
                                idempotency_key="e1:1000001:1:15:7")
    assert r2["status"] == "confirmed"
    st2 = w2._apply_decision(r2["decision"], _apply_ctx("pubC"))
    assert st2 == "applied"
    # Sin duplicado fisico: un solo efecto escrito.
    assert len(list(hechos.iterdir())) == 1


def test_A09_F03_secuencia_D_fallo_permanente_terminal(tmp_path):
    v = _unit([1, 0, 0, 0])

    def pub_fail(dec):
        raise RuntimeError("fallo permanente")

    w, ident, sink, s = _e2e_worker(tmp_path, publisher=pub_fail,
                                    sink_ledger=tmp_path / "sinkD.jsonl")
    o = _obs(v, side=140.0, sharp=400.0)
    meta = {"temporal": "demonstrated", "track_key": "1:15:7",
            "event_ts": 100.0, "session_closed": False, "generation": "g1",
            "require_complete": True}
    terminal = None
    for _ in range(6):
        res = ident.release_hq_confirmation(
            "e1:1000001:1:15:7", applied=False, reason="error")
        terminal = res
        if res.get("state") == "terminal_error":
            break
    assert terminal["state"] == "terminal_error"
    assert ident.hq_confirm_terminal_error >= 1
    # Sin publicacion ficticia y sin memoria creciente de la clave.
    assert ident.hq_confirm_confirmed == 0
    assert "e1:1000001:1:15:7" not in ident._hq_confirm_pending
    assert "e1:1000001:1:15:7" not in ident._hq_confirm_seen


def test_A09_F03_e2e_directo_confirma_y_rechaza_con_persistencia(tmp_path):
    from motor.core import evidence_readback as er
    w, ident, sink, s = _e2e_worker(tmp_path)
    o = _obs(_unit([1, 0, 0, 0]), side=140.0, sharp=400.0)
    meta = {"temporal": "demonstrated", "track_key": "1:15:7",
            "event_ts": 100.0, "session_closed": False, "generation": "g1",
            "require_complete": True}
    r = ident.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15", meta=meta,
                              idempotency_key="e1:1000001:1:15:7")
    assert r["status"] == "confirmed"
    st = w._apply_decision(r["decision"], _apply_ctx("pubE2E"))
    assert st == "applied"
    assert sink.applied == 1
    assert ident.hq_confirm_confirmed == 1
    assert int(w.hq_assist_confirmed) == 1
    assert int(w.hq_assist_direct_confirmed) == 1
    # Persistencia real en disco (JPEG + sidecar + readback verificado).
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    jpgs = list(ev_dir.glob("*.jpg"))
    assert jpgs and list(ev_dir.glob("*.jpg.json"))
    res = er.readback_evidence(str(tmp_path), 1, "15", jpgs[0].stem,
                               sidecar_path=str(jpgs[0]) + ".json")
    assert res["ok"] and res["sidecar_ok"]
    assert int(w.evidence_readback_ok) == 1
    # Rechazo directo (embedding incompatible) sin mutar ni publicar.
    antes = len(list(ev_dir.glob("*.jpg")))
    ident._sessions["1:15:9"] = [s]
    s.key = "1:15:9"
    o_malo = _obs(_unit([0, 1, 0, 0]), side=140.0, sharp=400.0)
    meta_malo = dict(meta, track_key="1:15:9")
    r_malo = ident.confirm_with_hq(
        o_malo, session_key="1:15:9", event_id="e1", local_id=1,
        camera_id="15", meta=meta_malo, idempotency_key="e1:1000002:1:15:9")
    assert r_malo["status"] == "rejected"
    assert r_malo["decision"] is None
    assert len(list(ev_dir.glob("*.jpg"))) == antes


# ===========================================================================
# A10 / F08 — vencimiento, eviccion y estados terminales
# ===========================================================================

def test_A10_F08_eviccion_y_terminales(tmp_path, monkeypatch):
    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_wait_birth_s = 4.0
    cfg.hq_assist_max_age_s = 10.0
    w = _real_worker(cfg, tmp_path)
    fake = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["now"])
    for i in range(520):
        w._hq_note_request(f"1:15:{i}", _obs([1, 0, 0, 0], side=20),
                           "started")
        if len(w._hq_identity_pending) > 512:
            w._hq_prune_pending()
    w._hq_prune_pending()
    assert len(w._hq_identity_pending) <= 512
    term = w._hq_identity_terminal
    assert sum(int(v) for v in term.values()) >= 8
    # Parada del motor: cancelacion terminal de todas las esperas.
    w._hq_note_request("1:15:999", _obs([1, 0, 0, 0], side=20), "started")
    w.shutdown()
    assert len(w._hq_identity_pending) == 0


# ===========================================================================
# A11 / F09 — readback tras publicar (sidecar real)
# ===========================================================================

def test_A11_F09_readback_verifica_sidecar_real(tmp_path):
    w = _real_worker(Config(), tmp_path)
    # Publicacion nueva: primero no existe nada -> fallo honesto.
    w._verify_evidence_readback({"local_id": 1, "camera_id": "15",
                                 "_foto_id": "fnew"})
    assert w.evidence_readback_fail == 1 and w.evidence_readback_ok == 0
    # Publicador real escribe JPEG + sidecar de evidencia.
    from motor.stream_inference_worker import file_publisher
    pub = file_publisher(str(tmp_path))
    pub({
        "key": "k1", "generation": "g1", "person": "P1", "camera_id": "15",
        "local_id": 1, "crop": b"\xff\xd8crop\xff\xd9",
        "frame": b"\xff\xd8frame\xff\xd9", "ts": 100.0, "foto_id": "fnew",
        "verdict": "reinforce", "reason": "hq_confirm",
        "evidence_version": 1, "frame_shape": [10, 20],
    })
    # Ahora el worker calcula la ruta DESPUES de publicar y verifica.
    w2 = _real_worker(Config(), tmp_path)
    w2._verify_evidence_readback({"local_id": 1, "camera_id": "15",
                                  "_foto_id": "fnew"})
    assert w2.evidence_readback_ok == 1 and w2.evidence_readback_fail == 0
    # Sidecar incoherente -> fallo observable.
    sc = tmp_path / "motor" / "photo_evidence" / "1" / "15" / "fnew.jpg.json"
    sc.write_text(json.dumps({"foto_id": "otro"}), encoding="utf-8")
    w3 = _real_worker(Config(), tmp_path)
    w3._verify_evidence_readback({"local_id": 1, "camera_id": "15",
                                  "_foto_id": "fnew"})
    assert w3.evidence_readback_fail == 1


# ===========================================================================
# A12 / F02 — smoke: marcador, proceso obsoleto, flags y monitorizacion
# ===========================================================================

def _smoke_env(tmp_path, *, active_local, active_mail, local_sha=None,
               mail_sha=None, marker_sha=None, marker_ts=1_500_000_000,
               proc_ts=2_000_000_000, status_flags=None,
               mail_flags=None, metrics_ok=True):
    root = tmp_path / "repo"
    (root / "deploy").mkdir(parents=True)
    shutil.copy(os.path.join("deploy", "smoke_v44.sh"),
                root / "deploy" / "smoke_v44.sh")
    shutil.copy(os.path.join("deploy", "rf_deploy_marker.sh"),
                root / "deploy" / "rf_deploy_marker.sh")
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(root), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=a@b",
                    "-c", "user.name=a", "commit", "-q", "-m", "init"],
                   check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"]).decode().strip()
    local_sha = local_sha or sha
    mail_sha = mail_sha or sha
    mdir = tmp_path / "markers"
    (mdir / "ojos").mkdir(parents=True)
    (mdir / "laboral").mkdir(parents=True)
    msha = marker_sha if marker_sha is not None else sha
    for rol in ("ojos", "laboral"):
        (mdir / rol / "last_deploy.txt").write_text(
            f"sha={msha}\nts={marker_ts}\n", encoding="utf-8")
    # Estado de proceso con flags efectivos (ojos).
    logs = root / "motor" / "logs"
    logs.mkdir(parents=True)
    flags = status_flags if status_flags is not None else {
        "RF_PURITY_QUARANTINE_VETO": {"value": True},
        "RF_MERGE_IMPURE_DST_GUARD": {"value": True},
        "RF_MERGE_SIDE_MOVING": {"value": True},
        "RF_HQ_IDENTITY_ASSIST": {"value": True},
        "RF_HQ_ASSIST_REQUIRE_HQ_OFFER": {"value": True},
        "RF_HQ_ASSIST_REQUIRE_SAME_TRACK": {"value": True},
        "RF_HQ_ASSIST_SHADOW": {"value": False},
        "RF_MERGE_SINGLETON_SAME_CAM": {"value": False},
    }
    (logs / "stream_status.json").write_text(json.dumps({
        "generation": "g1", "effective_flags": flags,
        # V4.12: el smoke exige captura REAL (latido + camaras con frames).
        "heartbeat": {"inference_heartbeat_age_s": 0.5,
                      "cameras_con_frames_30s": 5},
        "lifecycle": {"stopping": False}}), encoding="utf-8")
    # V4.8 C02: flags efectivos POR ROL (proceso vivo) del pipeline clasico
    # (ojos): photo consume AE, clasificador/pipeline la politica de identidad.
    _MAP = {
        "RF_PURITY_QUARANTINE_VETO": "purity_quarantine_veto",
        "RF_MERGE_IMPURE_DST_GUARD": "merge_impure_dst_guard",
        "RF_MERGE_SIDE_MOVING": "merge_side_moving",
        "RF_HQ_IDENTITY_ASSIST": "hq_identity_assist",
        "RF_HQ_ASSIST_REQUIRE_HQ_OFFER": "hq_assist_require_hq_offer",
        "RF_HQ_ASSIST_REQUIRE_SAME_TRACK": "hq_assist_require_same_track",
        "RF_HQ_ASSIST_SHADOW": "hq_assist_shadow",
        "RF_MERGE_SINGLETON_SAME_CAM": "merge_singleton_same_cam",
    }
    base_flags = {}
    for rk, v in flags.items():
        if rk in _MAP:
            base_flags[_MAP[rk]] = int(bool(v.get("value")
                                            if isinstance(v, dict) else v))
    for rol in ("clasificador", "pipeline", "photo"):
        fl = dict(base_flags)
        if rol == "photo":
            fl.update({"ae_enabled": 1, "ae": 1, "ae_shadow": 0})
        (logs / f"effective_flags_{rol}.json").write_text(json.dumps(
            {"role": rol, "pid": os.getpid(), "started": time.time(),
             "flags": fl}), encoding="utf-8")
    metrics = tmp_path / "metricas.jsonl"
    if metrics_ok:
        metrics.write_text(json.dumps({
            "ts": time.time(), "establecimientos": {"1": {
                "presente": True, "generacion": "g1",
                "metricas": {"clasico_fotos": 5}}}}) + "\n",
            encoding="utf-8")
    (root / ".env").write_text(
        "RF_PROD_HOST=h\nRF_PROD_SSH_USER=root\nRF_PROD_SSH_PASS=x\n"
        "RF_PROD_PATH=/tmp/p\n", encoding="utf-8")
    binp = tmp_path / "bin"
    binp.mkdir(exist_ok=True)
    (binp / "systemctl").write_text(f"""#!/bin/sh
cmd="$1"; shift
case "$cmd" in
  is-enabled) echo enabled ;;
  is-active)
    case ",{active_local}," in *",$1,"*) echo active;; *) echo inactive;; esac ;;
  show) echo "{proc_ts}" ;;
  *) echo ok ;;
esac
""", encoding="utf-8")
    mf = mail_flags if mail_flags is not None else (
        "purity_quarantine_veto=1 merge_impure_dst_guard=1 "
        "merge_side_moving=1 hq_identity_assist=1 "
        "hq_assist_require_hq_offer=1 hq_assist_require_same_track=1 "
        "hq_assist_shadow=0 merge_singleton_same_cam=0 "
        "multiscale_detect=1 ae_enabled=1 ae=1 ae_shadow=0 retro_buffer=1 "
        "rescue=1 rescue_fusion=1 keep_low_quality=1 "
        "preserve_native_resolution=1 best_photo_v3=1 hq_history=1")
    mmetrics = json.dumps({"age_s": 10.0, "establecimientos": 1, "ok_est": 1})
    (binp / "sshpass").write_text('#!/bin/sh\nshift 2\nexec ssh "$@"\n',
                                   encoding="utf-8")
    (binp / "ssh").write_text(f"""#!/bin/sh
cmd="$*"
case "$cmd" in
  *rev-parse*origin/main*) echo "{mail_sha}" ;;
  *rev-parse*) echo "{mail_sha}" ;;
  *is-active*)
    s=$(printf '%s' "$cmd" | sed -n "s/.*is-active[ ]*'\\([^']*\\)'.*/\\1/p")
    if [ -z "$s" ]; then
      s=$(printf '%s' "$cmd" | sed -n 's/.*is-active[ ]*\\([^ ]*\\).*/\\1/p')
    fi
    case ",{active_mail}," in *",$s,"*) echo active;; *) echo inactive;; esac ;;
  *"cat "*last_deploy.txt*) printf 'sha=%s\\nts=%s\\n' "{msha}" "{marker_ts}" ;;
  *"systemctl show"*) echo "{proc_ts}" ;;
  *inference_heartbeat_age_s*) echo '{{"age_s": 1.0, "hb_s": 0.5, "cams": 5, "stopping": false}}' ;;
  *"python3 -c"*"metricas"*|*metricas*) echo '{mmetrics}' ;;
  *"python3 -c"*) echo "{mf}" ;;
  *) echo "" ;;
esac
""", encoding="utf-8")
    for p in ("systemctl", "sshpass", "ssh"):
        os.chmod(binp / p, 0o755)
    env = dict(os.environ)
    env["PATH"] = f"{binp}:{env['PATH']}"
    env["RF_DEPLOY_MARKER_DIR"] = str(mdir)
    env["RF_METRICS_FILE"] = str(metrics)
    return root, env


def _required_local():
    return ("rf-capturador,rf-detector,rf-clasificador,"
            "rf-clasificador-serve,rf-photo,rf-pipeline,rf-live,"
            "rf-vinculador,rf-v45-metrics.timer")


def _required_mail():
    return ("rf-stream,rf-stream-viavalentia,rf-clasificador,"
            "rf-photo,rf-live,rf-v45-metrics.timer")


def _run_smoke(root, env):
    return subprocess.run(["bash", str(root / "deploy" / "smoke_v44.sh")],
                          env=env, capture_output=True, text=True)


def test_A12_F02_smoke_ok_con_marcador_y_procesos_nuevos(tmp_path):
    root, env = _smoke_env(tmp_path, active_local=_required_local(),
                           active_mail=_required_mail())
    r = _run_smoke(root, env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_A12_F02_smoke_falla_proceso_obsoleto(tmp_path):
    root, env = _smoke_env(tmp_path, active_local=_required_local(),
                           active_mail=_required_mail(),
                           proc_ts=1_000_000_000)
    r = _run_smoke(root, env)
    assert r.returncode != 0
    assert "arranco antes del despliegue" in (r.stdout + r.stderr)


def test_A12_F02_smoke_falla_flags_incorrectos(tmp_path):
    root, env = _smoke_env(
        tmp_path, active_local=_required_local(), active_mail=_required_mail(),
        status_flags={
            "RF_PURITY_QUARANTINE_VETO": {"value": True},
            "RF_MERGE_IMPURE_DST_GUARD": {"value": True},
            "RF_MERGE_SIDE_MOVING": {"value": True},
            "RF_HQ_IDENTITY_ASSIST": {"value": True},
            "RF_HQ_ASSIST_REQUIRE_HQ_OFFER": {"value": True},
            "RF_HQ_ASSIST_REQUIRE_SAME_TRACK": {"value": True},
            "RF_HQ_ASSIST_SHADOW": {"value": True},
            "RF_MERGE_SINGLETON_SAME_CAM": {"value": False},
        })
    r = _run_smoke(root, env)
    assert r.returncode != 0
    assert "hq_assist_shadow" in (r.stdout + r.stderr)


def test_A12_F02_smoke_falla_marcador_sha_y_monitorizacion(tmp_path):
    sha = None  # forzar main distinto del marcador
    root, env = _smoke_env(tmp_path, active_local=_required_local(),
                           active_mail=_required_mail(),
                           marker_sha="0" * 40)
    r = _run_smoke(root, env)
    assert r.returncode != 0
    assert "marcador" in (r.stdout + r.stderr)
    root2, env2 = _smoke_env(tmp_path / "b", active_local=_required_local(),
                             active_mail=_required_mail(), metrics_ok=False)
    # sin archivo de metricas con marcador -> falla
    r2 = _run_smoke(root2, env2)
    assert r2.returncode != 0
    assert "monitorizacion" in (r2.stdout + r2.stderr)


# ===========================================================================
# A13 — flujo HQ completo: ROI, vigencia de contexto y evaluacion real
# ===========================================================================

def test_A13_roi_normalizada_y_validacion(tmp_path):
    from motor.core.hq_capture import HQCaptureManager
    w = _real_worker(Config(), tmp_path)
    img = SimpleNamespace(shape=(480, 640, 3))
    roi = w._roi_normalizada((64, 48, 320, 240), img)
    assert roi == (0.1, 0.1, 0.5, 0.5)
    assert w._roi_normalizada((10, 10, 10, 20), img) is None
    # El gestor HQ rechaza un ROI en pixeles (>1) y no recorta mal.
    mgr = HQCaptureManager(on_frame=lambda *a, **k: None,
                           cfg=SimpleNamespace(hq_capture_enabled=True,
                                               hq_max_concurrent=1,
                                               hq_window_s=3.0,
                                               hq_keepalive_s=20.0,
                                               hq_cooldown_s=0.0,
                                               hq_assist_max_age_s=10.0,
                                               hq_open_timeout_ms=8000))
    assert mgr._roi_valida((100, 100, 300, 300)) is None
    assert mgr._roi_valida((0.1, 0.1, 0.5, 0.5)) == (0.1, 0.1, 0.5, 0.5)


def test_A13_contexto_vigente_tras_latencia_de_apertura(tmp_path, monkeypatch):
    from motor.core.hq_capture import HQCaptureManager
    cfg = SimpleNamespace(hq_capture_enabled=True, hq_max_concurrent=1,
                          hq_window_s=3.0, hq_keepalive_s=20.0,
                          hq_cooldown_s=0.0, hq_assist_max_age_s=10.0,
                          hq_open_timeout_ms=8000, hq_fps=4.0,
                          hq_max_crop_side=640.0)
    reloj = {"now": 100.0}
    frames = []

    class _Cap:
        def start(self):
            pass
        def read_latest(self, t):
            return (False, None, 0.0, 0)
        def stop(self):
            pass

    mgr = HQCaptureManager(on_frame=lambda *a, **k: frames.append(a),
                           cfg=cfg, opener=lambda url: _Cap(),
                           clock=lambda: reloj["now"])
    ctx = {"session_key": "1:15:7", "event_id": "e1", "ts": reloj["now"],
           "clock_domain": "captura"}
    res = mgr.request("15", 1, "rtsp://x/sub", roi=(0.1, 0.1, 0.5, 0.5),
                      context=ctx)
    assert res == "started"
    # La apertura del stream principal tarda ~5 s (> window=3 s).
    reloj["now"] = 105.0
    sess = mgr._sessions.get("15")
    assert sess is not None
    assert sess.active_context(reloj["now"]) is not None
    try:
        mgr.stop()
    except Exception:
        pass


def test_A13_worker_on_sin_identidad_pasa_roi_normalizada(tmp_path, monkeypatch):
    v = _unit([1, 0, 0, 0])
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    seen = {}

    class _Id:
        def prescore(self, *a, **k):
            return None
        def decide(self, *a, **k):
            from motor.core.identity_service import IdentityDecision, DEFER
            return IdentityDecision(DEFER, "hq_birth_wait", person=None,
                                    session_key="1:15:7")
        def statistics(self, *a, **k):
            return {}

    from motor.local_publication_sink import PublicationSink
    sink = PublicationSink(str(tmp_path / "sink.jsonl"), lambda d: None, "g1")
    w = _real_worker(cfg, tmp_path, sink=sink, identity=_Id())
    # V4.7 B02: fuente real de recuperacion del fotograma original.
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "c1hash", "size": 1000, "ts": 100.0,
        "clock_domain": "captura"}
    def on_sin(cam, roi=None, context=None):
        seen["roi"] = roi
        seen["ctx"] = context
        return "started"
    w.on_sin_identidad = on_sin
    import motor.stream_inference_worker as siw
    monkeypatch.setattr(siw, "face_sharpness", lambda *a, **k: 200.0,
                        raising=False)
    face = SimpleNamespace(embedding=v, bbox=(64, 48, 320, 240),
                           det_score=0.99, pose=None)
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    from motor.core.pipeline_contracts import FrameCandidate
    cand = FrameCandidate(candidate_id="c1", event_id="e1", local_id=1,
                          camera_id="15", frame_idx=5, frame_ts=100.0,
                          bucket_idx=0, quality=0.0, motion_ratio=0.0,
                          priority=1)
    # Solo nos interesa el disparo de on_sin_identidad: _handle completo puede
    # publicar; se tolera cualquier error posterior del sink ausente.
    try:
        w._handle(cand, img, face, 0)
    except Exception:
        pass
    assert seen.get("roi") == (0.1, 0.1, 0.5, 0.5)
    ctx = seen.get("ctx") or {}
    assert ctx.get("frame_id") == "c1"
    assert ctx.get("frame_bytes", 0) > 0
    assert ctx.get("frame_sha256") == "c1hash"
    assert ctx.get("frame_retrievable") is True
    assert ctx.get("clock_domain") == "captura"
