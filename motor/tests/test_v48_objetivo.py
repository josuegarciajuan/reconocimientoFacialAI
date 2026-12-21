"""RF V4.8 — pruebas de cierre del objetivo real de captura y clasificación
(C01–C06) en ojos, rf-oficina (local 1) y rf-viavalentia (local 3).

Material sintético en directorios temporales; se ejercitan componentes reales
(InferenceWorker, StreamRunner, HQCaptureManager, identity_service, governor,
motor de evidencia, smoke y auditor de cobertura).
"""
from __future__ import annotations

import json
import os
import re
import time
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.identity_service import (
    MATCH, DEFER, DISCARD, IdentityDecision, AutonomousIdentityService,
    Observation, _Session)
from motor.core.pipeline_contracts import FrameCandidate


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(a))
    return a / n if n > 0 else a


class _MiniStore:
    def __init__(self, encs):
        self._encs = {k: np.asarray(v, dtype=np.float32)
                      for k, v in encs.items()}

    def persons(self):
        return list(self._encs)

    def person(self, cod):
        return {"encodings": list(self._encs.get(cod, []))}

    def person_encodings(self, cod):
        return self._encs.get(cod)

    def count(self, cod):
        return len(self._encs.get(cod, []))

    def version(self):
        return 1


def _face(vec=None, bbox=(64, 48, 320, 240), score=0.99):
    return SimpleNamespace(
        embedding=_unit(vec if vec is not None else [1, 0, 0, 0]),
        bbox=bbox, det_score=score, pose=None, kps=None)


def _cand(candidate_id="c1", event_id="e1", frame_idx=5, ts=100.0,
          source="", priority=1, camera_id="15"):
    return FrameCandidate(
        candidate_id=candidate_id, event_id=event_id, local_id=1,
        camera_id=camera_id, frame_idx=frame_idx, frame_ts=ts,
        bucket_idx=0, quality=0.0, motion_ratio=0.0, priority=priority,
        source=source)


def _worker(tmp_path, identity=None, cfg=None, on_sin=None, sink=None):
    from motor.stream_inference_worker import InferenceWorker
    cfg = cfg or Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    cfg.busto_enabled = False
    cfg.prefilter_enabled = False
    cfg.stream_publish_sin_rostro = True
    cfg.publish_sin_rostro = True
    cfg.identity_sharpness_normalize = False
    w = InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {},
                               stats=lambda: {}),
        supervisor=None, buffer_for=lambda *a: None,
        release=lambda *a: None, store=None, cfg=cfg, sink=sink,
        identity=identity,
        review_root=str(tmp_path), local_id=1, generation="g1")
    if on_sin is not None:
        w.on_sin_identidad = on_sin
    return w


class _MatchIdentity:
    def prescore(self, *a, **k):
        return None

    def decide(self, obs, **kw):
        return IdentityDecision(
            MATCH, "match", person="P1",
            session_key=str(kw.get("session_key") or "1:15:7"))


# ===========================================================================
# C01 — LA RUTA NORMAL DE CARAS CON MATCH ENVÍA CONTEXTO HQ
# ===========================================================================

def test_C01_match_normal_dispara_hq_con_contexto_real_y_sin_duplicar(
        tmp_path, monkeypatch):
    """Un MATCH normal en _handle debe disparar la petición HQ CON CONTEXTO
    (antes solo lo hacían DISCARD/DEFER/sin rostro => context_absent=100 %)."""
    import motor.stream_inference_worker as siw
    monkeypatch.setattr(siw, "face_sharpness", lambda *a, **k: 200.0,
                        raising=False)

    calls = []
    w = _worker(tmp_path, identity=_MatchIdentity(),
                on_sin=lambda cam, roi=None, context=None: (
                    calls.append((cam, roi, context)) or "started"))
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "hash-orig", "size": 1234, "ts": 100.0,
        "clock_domain": "captura"}
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    w._handle(_cand(), img, _face(), 0)
    assert len(calls) == 1, f"se esperaba UNA peticion HQ, hubo {len(calls)}"
    cam, roi, ctx = calls[0]
    assert cam == "15"
    assert roi == (0.1, 0.1, 0.5, 0.5)
    for k in ("camera_id", "event_id", "session_key", "frame_idx", "ts",
              "bbox", "roi_norm", "ref_size", "frame_id", "frame_sha256",
              "frame_bytes", "frame_retrievable", "clock_domain"):
        assert k in ctx, f"falta {k} en el contexto HQ"
    assert ctx["camera_id"] == "15" and ctx["event_id"] == "e1"
    assert ctx["session_key"].startswith("1:15:")
    assert ctx["frame_idx"] == 5 and ctx["ts"] == 100.0
    assert ctx["frame_sha256"] == "hash-orig"
    assert ctx["frame_bytes"] == 1234
    assert ctx["frame_retrievable"] is True
    assert ctx["clock_domain"] == "captura"
    assert ctx["ref_size"] == [640, 480]

    # Un candidato hq_confirm NO vuelve a pedir HQ (no duplica ni hace bucle).
    class _ConfirmId(_MatchIdentity):
        def confirm_with_hq(self, *a, **k):
            return {"status": "rejected"}

    w2 = _worker(tmp_path, identity=_ConfirmId(),
                 on_sin=lambda *a, **k: calls.append(1))
    w2.frame_resolver = lambda *a: {"ok": True, "sha256": "h", "size": 1,
                                    "ts": 100.0, "clock_domain": "captura"}
    hq_ctx = {"event_id": "e1", "session_key": "1:15:7", "ts": 100.0,
              "frame_id": "orig-1", "frame_sha256": "hash-orig",
              "frame_bytes": 1234, "frame_retrievable": True,
              "clock_domain": "captura", "hq_active": True,
              "camera_id": "15"}
    antes = len(calls)
    w2._handle(_cand(candidate_id="hq-15-1", frame_idx=1_000_001,
                     source="hq_confirm"), img, _face(), 0,
               hq_confirm=dict(hq_ctx))
    assert len(calls) == antes, "hq_confirm volvio a pedir HQ (duplicado)"


def test_C01_flujo_completo_runner_worker_hq_lento_confirma_y_rechaza(
        tmp_path, monkeypatch):
    """Flujo completo sintético: HQCaptureManager con apertura lenta (~11 s),
    contexto de pase, fotograma HQ -> _on_hq_frame como hq_confirm ->
    confirm_with_hq confirmado persistido; y rechazo sin mutación."""
    from motor.core.hq_capture import HQCaptureManager
    from motor.stream_runner import StreamRunner

    cfg = Config()
    cfg.hq_capture_enabled = True
    cfg.hq_keepalive_s = 20.0
    cfg.hq_window_s = 3.0
    cfg.hq_open_timeout_ms = 8000
    cfg.hq_assist_max_age_s = 10.0
    cfg.hq_cooldown_s = 0.0
    cfg.hq_fps = 50.0
    cfg.hq_identity_assist = True

    t = {"now": 1000.0}
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    entregas = []

    class _Cap:
        def __init__(self):
            self.n = 0

        def start(self):
            pass

        def read_latest(self, timeout):
            self.n += 1
            if self.n == 1:
                t["now"] += 11.3  # apertura real del main
            t["now"] += 0.02
            return True, frame, t["now"], 0

        def stop(self):
            pass

    mgr = HQCaptureManager(
        on_frame=lambda cam, loc, ts, jpeg, roi, ctx=None: entregas.append(
            (cam, loc, ts, jpeg, roi, ctx)),
        cfg=cfg, opener=lambda url: _Cap(), clock=lambda: t["now"])

    # 1) Worker con MATCH normal produce el contexto con trazabilidad real.
    import motor.stream_inference_worker as siw
    monkeypatch.setattr(siw, "face_sharpness", lambda *a, **k: 200.0,
                        raising=False)
    ctxs = []
    w = _worker(tmp_path, identity=_MatchIdentity(),
                on_sin=lambda cam, roi=None, context=None: (
                    ctxs.append(context) or "started"))
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "hash-orig", "size": 1234, "ts": 100.0,
        "clock_domain": "captura"}
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    base = time.time()
    w._handle(_cand(ts=base - 5.0), img, _face(), 0)
    assert len(ctxs) == 1
    ctx = dict(ctxs[0])
    # El runner anade request_wall al pedir/refrescar la sesion HQ.
    ctx["request_wall"] = base
    ctx["hq_active"] = True

    # 2) La petición abre una sesión HQ con ESE contexto.
    res = mgr.request("15", 1, "rtsp://x/main", roi=(0.1, 0.1, 0.5, 0.5),
                      context=ctx)
    assert res in ("started", "active")
    deadline = time.time() + 3.0
    while not entregas and time.time() < deadline:
        time.sleep(0.01)
    mgr.stop()
    assert entregas, "no llego ningun fotograma HQ tras la apertura lenta"
    _cam, _loc, _ts, jpeg, _roi, ctx_ok = entregas[0]
    assert ctx_ok is not None, "fotograma HQ sin contexto (context_absent)"
    snap = mgr.snapshot()
    assert int(snap["stats"].get("context_absent", 0)) == 0

    # 3) _on_hq_frame produce un hq_confirm y _handle ejecuta confirm_with_hq.
    v = np.asarray([20.0, 0.0, 0.0, 0.0], dtype=np.float32)
    store = _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(
        store, Config(), clock=lambda: 100.0,
        hq_ledger_path=str(tmp_path / "ledger.json"))
    s = _Session(key=str(ctx.get("session_key")), local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions[str(ctx.get("session_key"))] = [s]

    submitted = []

    class _Buf:
        def push(self, *a, **k):
            pass

        def pin(self, *a, **k):
            return True

        def unpin(self, *a, **k):
            return True

    class _Sup:
        def submit(self, worker, cand):
            submitted.append(cand)
            return SimpleNamespace(value="accepted")

    class _Broker:
        def pending_by_camera(self):
            return {}

    rt = SimpleNamespace(buffer=_Buf(), worker=SimpleNamespace(),
                         spec=SimpleNamespace(local_id=1))
    r = StreamRunner.__new__(StreamRunner)
    r.broker = _Broker()
    r.supervisor = _Sup()
    r.broker_v2 = False
    r._runtime_for = lambda cam: rt
    r._capture_cfg = lambda: cfg
    r._on_hq_frame("15", 1, base + 11.3, jpeg, roi=(0.1, 0.1, 0.5, 0.5),
                   context=dict(ctx_ok))
    assert len(submitted) == 1 and submitted[0].source == "hq_confirm"
    cand_hq = submitted[0]

    cfg2 = Config()
    cfg2.stream_hq_enabled = False
    cfg2.pending_pool_cross_camera = False
    cfg2.stream_torso_enabled = False
    cfg2.best_photo_v3 = False
    cfg2.identity_sharpness_normalize = False
    cfg2.identity_min_sharpness = 0.0
    w2 = _worker(tmp_path, identity=svc, cfg=cfg2)
    w2.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "hash-orig", "size": 1234, "ts": 100.0,
        "clock_domain": "captura"}
    face = SimpleNamespace(embedding=v, bbox=(100, 100, 300, 300),
                           det_score=0.99, pose=None, kps=None)
    w2._handle(cand_hq, img, face, 0, hq_confirm=dict(cand_hq.hq_context))
    assert int(w2.hq_assist_requests) >= 1
    assert int(getattr(w2, "hq_assist_temporal_rejected", 0)) == 0
    # La confirmación llegó a evaluarse en identidad (no rechazo temporal).
    assert svc.hq_confirm_temporal_rejected == 0

    # 4) Rechazo sin mutación: sin fuente real de correspondencia -> unknown.
    w3 = _worker(tmp_path, identity=svc, cfg=cfg2)
    w3.frame_resolver = lambda *a: {"ok": False}
    antes = svc.hq_confirm_confirmed
    w3._handle(cand_hq, img, face, 0, hq_confirm=dict(cand_hq.hq_context))
    assert int(w3.hq_assist_temporal_rejected) >= 1
    assert svc.hq_confirm_confirmed == antes


# ===========================================================================
# C02 — FLAGS REALES POR PROCESO EN OJOS (clasificador/pipeline)
# ===========================================================================

def test_C02_runtime_flags_reflejan_config_from_env(tmp_path, monkeypatch):
    """clasificador.py y pipeline_service.py deben crear Config.from_env ANTES
    de escribir runtime_flags y pasar cfg (no los defaults de Config())."""
    from motor.core import runtime_flags as rf
    from motor.core.config import Config

    monkeypatch.setenv("RF_AE_ENABLED", "1")
    monkeypatch.setenv("RF_AE", "1")
    monkeypatch.setenv("RF_AE_SHADOW", "0")
    monkeypatch.setenv("RF_RESCUE", "1")
    monkeypatch.setenv("RF_KEEP_LOW_QUALITY", "1")
    cfg = Config.from_env(str(tmp_path))
    rf.write_runtime_flags(str(tmp_path), role="clasificador", pid=os.getpid(),
                           config=cfg)
    data = rf.read_runtime_flags(str(tmp_path), role="clasificador",
                                 alive_only=True)
    fl = data["flags"]
    assert fl["ae_enabled"] == 1 and fl["ae"] == 1 and fl["ae_shadow"] == 0
    assert fl["rescue_enabled"] == 1 and fl["keep_low_quality"] == 1

    # Con los defaults de Config() (lo que hacía antes el codigo) el valor es
    # distinto: ese era el bug C02 (ae_enabled=0 aunque el proceso usa 1).
    monkeypatch.delenv("RF_AE_ENABLED", raising=False)
    monkeypatch.delenv("RF_AE", raising=False)
    monkeypatch.delenv("RF_AE_SHADOW", raising=False)
    dflt = rf.effective_flags(Config())
    assert int(dflt.get("ae_enabled", 0)) == 0
    assert int(dflt.get("ae_shadow", 1)) == 1

    # El codigo real llama write_runtime_flags DESPUES de Config.from_env y con
    # config=cfg en ambos procesos.
    for path, role in (("motor/clasificador.py", "clasificador"),
                       ("motor/pipeline_service.py", "pipeline")):
        src = open(path, encoding="utf-8").read()
        call = re.search(
            r"write_runtime_flags\([^)]*role=[\"']" + role + r"[\"'][^)]*\)",
            src, re.S)
        assert call, f"{path}: falta write_runtime_flags role={role}"
        assert "config=" in call.group(0), (
            f"{path}: write_runtime_flags no recibe config=cfg (C02)")
        pos_cfg = src.find("Config.from_env")
        pos_call = src.find(call.group(0))
        assert pos_cfg != -1 and pos_cfg < pos_call, (
            f"{path}: escribe flags antes de Config.from_env")


def test_C02_smoke_valida_flags_por_rol_sin_fusionar(tmp_path):
    """El smoke lee runtime_flags POR ROL (photo/clasificador/pipeline) y un
    valor incorrecto del rol que consume el proceso hace fallar el chequeo."""
    smoke = open("deploy/smoke_v44.sh", encoding="utf-8").read()
    assert "CFG_ROLE_PY" in smoke
    assert "ojos/photo" in smoke and "ojos/clasificador" in smoke \
        and "ojos/pipeline" in smoke
    # CFG_PY ya no fusiona roles distintos con read_runtime_flags.
    cfg_py = smoke.split("CFG_PY='", 1)[1].split("'\n", 1)[0]
    assert "read_runtime_flags" not in cfg_py

    # Simula dos roles vivos con valores distintos (photo correcto, clasificador
    # incorrecto) y verifica que el script por rol devuelve el suyo (sin mezclar).
    from motor.core import runtime_flags as rf
    root = tmp_path / "proj"
    os.makedirs(root / "motor" / "logs", exist_ok=True)
    rf.write_runtime_flags(str(root), role="photo", pid=os.getpid(), extra={
        "RF_AE_ENABLED": 1, "RF_AE": 1, "RF_AE_SHADOW": 0})
    rf.write_runtime_flags(str(root), role="clasificador", pid=os.getpid(),
                           extra={"RF_AE_ENABLED": 0, "RF_AE": 0,
                                  "RF_AE_SHADOW": 1})
    code = smoke.split("CFG_ROLE_PY='", 1)[1].split("'\n", 1)[0]
    import subprocess
    import sys
    out_photo = subprocess.check_output(
        [sys.executable, "-c", code, str(root), "photo"],
        text=True).strip()
    out_clas = subprocess.check_output(
        [sys.executable, "-c", code, str(root), "clasificador"],
        text=True).strip()
    assert "ae_enabled=1" in out_photo and "ae_shadow=0" in out_photo
    assert "ae_enabled=0" in out_clas and "ae_shadow=1" in out_clas


# ===========================================================================
# C03 — SIDECARS HUÉRFANOS GESTIONADOS SIN BORRAR EVIDENCIA
# ===========================================================================

def test_C03_sidecars_huerfanos_archivados_sin_borrar_evidencia(tmp_path):
    from motor.core import evidence_readback as er

    base = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    base.mkdir(parents=True)
    # Evidencia real: JPEG + sidecar pareja (NO se toca).
    (base / "real.jpg").write_bytes(b"\xff\xd8real\xff\xd9")
    (base / "real.jpg.json").write_text(json.dumps({"foto_id": 1}),
                                        encoding="utf-8")
    # Huérfanos antiguos: sidecars sin JPEG.
    for i in range(3):
        (base / f"huerfano{i}.jpg.json").write_text(
            json.dumps({"foto_id": 100 + i}), encoding="utf-8")
    # Índice final (no es un sidecar .jpg.json huérfano).
    (tmp_path / "motor" / "photo_evidence" / "final_index.json").write_text(
        json.dumps({"entries": {}}), encoding="utf-8")

    # Dry-run: solo detecta, no mueve nada.
    rep0 = er.archive_orphan_sidecars(str(tmp_path), apply=False)
    assert rep0["orphans"] == 3 and rep0["moved"] == 0
    assert (base / "huerfano0.jpg.json").is_file()

    # Aplicar: mueve los 3 huérfanos a archivo con manifest, conserva el JPEG
    # real y su sidecar pareja.
    rep = er.archive_orphan_sidecars(str(tmp_path), apply=True,
                                     stamp="20261221T000000Z")
    assert rep["orphans"] == 3 and rep["moved"] == 3
    assert (base / "real.jpg").is_file()
    assert (base / "real.jpg.json").is_file()
    for i in range(3):
        assert not (base / f"huerfano{i}.jpg.json").exists()
    manifest = os.path.join(rep["archive_dir"], "manifest.json")
    assert os.path.isfile(manifest)
    data = json.load(open(manifest, encoding="utf-8"))
    assert data["moved"] == 3 and len(data["entries"]) == 3
    assert all(e["sha256"] for e in data["entries"])
    # Tras archivar no quedan huérfanos.
    assert er.scan_orphan_sidecars(str(tmp_path)) == []


# ===========================================================================
# C04 — CAPTURA DE CARAS PEQUEÑAS/LEJANAS/BORROSAS: TRABAJO REAL
# ===========================================================================

def test_C04_governor_trickle_en_alto_no_en_critico():
    from motor.core.resource_governor import ResourceGovernor, Umbrales

    t = {"now": 0.0}
    gov = ResourceGovernor(umbrales=Umbrales(), reloj=lambda: t["now"])
    gov.estado = "ALTO"
    assert gov.permite_prioridad(7) is False
    # Goteo: 1 trabajo opcional por intervalo (no bloqueo permanente).
    assert gov.permite_trickle("rescue", prioridad=7) is True
    assert gov.permite_trickle("rescue", prioridad=7) is False
    t["now"] += 60.0
    assert gov.permite_trickle("rescue", prioridad=7) is True
    # En CRITICO no se concede goteo.
    gov.estado = "CRITICO"
    t["now"] += 100.0
    assert gov.permite_trickle("rescue", prioridad=7) is False
    # Si la prioridad ya está permitida no consume cupo.
    gov.estado = "NORMAL"
    assert gov.permite_trickle("x", prioridad=3) is True


def test_C04_ae_no_bloqueada_para_siempre_en_gobernador_alto(monkeypatch):
    from motor.core.resource_governor import ResourceGovernor, Umbrales
    from motor.stream_inference_worker import InferenceWorker

    gov = ResourceGovernor(umbrales=Umbrales(), reloj=lambda: time.monotonic())
    gov.estado = "ALTO"
    w = InferenceWorker.__new__(InferenceWorker)
    w.resource_governor = gov
    w.cfg = Config()
    # Primera llamada: el goteo permite trabajar (no saturada).
    assert w._ae_saturated() is False
    assert int(getattr(w, "ae_governor_trickle", 0)) == 1
    # Inmediatamente después: sin cupo -> saturada (no inunda CPU).
    assert w._ae_saturated() is True
    # En CRITICO siempre saturada.
    gov.estado = "CRITICO"
    w2 = InferenceWorker.__new__(InferenceWorker)
    w2.resource_governor = gov
    w2.cfg = Config()
    assert w2._ae_saturated() is True


def test_C04_rescate_no_bloqueado_para_siempre_por_governor_alto(tmp_path):
    from motor.core.resource_governor import ResourceGovernor, Umbrales
    from motor.stream_inference_worker import InferenceWorker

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
    cfg.rescue_enabled = True
    cfg.rescue_min_frames = 1
    cfg.rescue_max_age_s = 30.0
    cfg.rescue_max_load = 0.0
    cfg.rescue_max_queue = 64
    cfg.rescue_breaker_fails = 50
    cfg.stream_hq_enabled = False
    cfg.object_registry_suppress = False
    cfg.apariencia_enabled = False
    cfg.busto_enabled = False
    cfg.prefilter_enabled = False
    cfg.facezone_enabled = False
    cfg.body_redetect_enabled = False
    cfg.stream_publish_sin_rostro = True
    cfg.stream_publish_presencia_sin_cara = True
    cfg.best_photo_v3 = False
    cfg.evidence_states_v3 = False
    cfg.keep_low_quality = False

    gov = ResourceGovernor(umbrales=Umbrales(), reloj=lambda: time.monotonic())
    gov.estado = "ALTO"

    class _Broker:
        def pending(self):
            return 0

        def pending_by_camera(self):
            return {}

        def stats(self):
            return {"saturated": False}

    class _Sink:
        def apply(self, rec):
            return "applied"

        def is_applied(self, k):
            return False

        def publish_candidate(self, *a, **k):
            return {"ok": True}

    class _Buf:
        def push(self, *a, **k):
            return True

        def pin(self, *a, **k):
            return True

        def unpin(self, *a, **k):
            return True

    w = InferenceWorker(
        broker=_Broker(), supervisor=None,
        buffer_for=lambda c: _Buf(), release=lambda c: None,
        store=None, cfg=cfg, sink=_Sink(), identity=None,
        generation="g1", local_id=1, review_root=str(tmp_path),
        max_frame_age_s=0.0, clock=lambda: time.time(),
        resource_governor=gov,
        analyze_fn=lambda im: [], decode_fn=lambda j: None,
        crop_fn=lambda im, f: np.asarray(im).copy(),
        encode_fn=lambda im: b"cropjpeg")

    obs = SimpleNamespace(embedding=np.array([1.0, 0.0, 0.0],
                                             dtype=np.float32))
    kps = np.array([[10, 10], [20, 12], [15, 20], [18, 18], [12, 15]],
                   dtype=np.float32)
    frame = (np.full((60, 60, 3), 100, np.uint8), kps, 1000.0)
    w._rescue_maybe(IdentityDecision(DISCARD, "small_face"), obs, "1:17:0",
                    camera_id="17", local_id=1, event_id="evt", frame_idx=0,
                    bbox=[10, 10, 50, 50], ts=1000.0, material=[frame])
    # Con ALTO, el primer intento se admite por goteo (no queda skipped.governor
    # para siempre); la cola recibe trabajo real o se contabiliza otra causa
    # legítima, pero NO un bloqueo permanente por governor.
    st = w.stats()["rescue"]
    assert int(st["skipped"].get("governor", 0)) == 0
    assert int(getattr(w, "rescue_governor_trickle", 0)) == 1
    assert (int(st.get("queued", 0)) + int(st.get("considered", 0))) >= 1


def test_C04_multiescala_ae_y_original_conservado_con_cara_pequena_borrosa():
    """Cara pequeña (<24 px) y borrosa: multiescala la recupera y AE mejora
    solo como derivado etiquetado; el original nunca se modifica."""
    import cv2
    from motor.core.multiscale_detector import (
        MultiscaleConfig, StagedMultiscalePipeline, new_faces)
    from motor.core.face_body_association import Region
    from motor.core import adaptive_enhancement as ae

    class _Face:
        def __init__(self, bbox, score=0.9):
            self.bbox = tuple(float(v) for v in bbox)
            self.det_score = float(score)
            self.kps = None

    img = np.zeros((480, 640, 3), dtype=np.uint8)
    rng = np.random.default_rng(7)
    img[200:226, 300:326] = rng.integers(60, 200, (26, 26, 3), dtype=np.uint8)
    antes = img.copy()
    inicial = [_Face((10, 10, 130, 130))]

    def _det(im):
        h, w = im.shape[:2]
        if (h, w) == (480, 640):
            return []
        return [_Face((w * 0.3, h * 0.3, w * 0.3 + 20, h * 0.3 + 20))]

    cfg = MultiscaleConfig(enabled=True, max_regions=2, max_tiles=4,
                           min_motion_indication=0.0,
                           stages=("body", "multiscale"))
    pipe = StagedMultiscalePipeline(_det, cfg, detector_high=_det,
                                    budget=lambda p: True)
    regions = [Region(bbox=(0.4, 0.35, 0.75, 0.65), kind="body")]
    res = pipe.run(img, initial_faces=inicial, regions=regions)
    assert np.array_equal(img, antes), "multiescala muto el original"
    nuevas = new_faces(inicial, res.faces)
    assert nuevas, "no recupero la cara pequena de la region"

    # AE sobre un recorte pequeño y borroso: original intacto, derivado
    # etiquetado (nunca sustituye ni prueba identidad).
    crop = cv2.GaussianBlur(img[196:230, 296:330], (5, 5), 0)
    crop_antes = crop.copy()
    r = ae.enhance(crop, config=ae.AdaptiveEnhancementConfig())
    assert np.array_equal(crop, crop_antes), "AE muto el original"
    assert np.array_equal(r.original, crop_antes)
    for d in r.derivatives:
        assert getattr(d, "label", "") != ""
        assert d.image is not crop
    assert "original_preserved" not in str(r.plan)  # plan sin mutar datos


# ===========================================================================
# C05 — COBERTURA/PRECISIÓN MEDIDA HONESTA (sin inventar porcentajes)
# ===========================================================================

def test_C05_auditor_no_inventa_cobertura_sin_banco_y_plantilla_util(tmp_path):
    from motor.audit import objetivo_cobertura as oc
    rep = oc.informe(str(tmp_path), 3, banco_path=None)
    assert rep["cobertura_medida"] is False
    assert rep["banco"] is None
    assert "NO esta medida" in rep["motivo"]
    # La plantilla de anotación humana incluye tamaño/nitidez/identidad.
    p = oc.plantilla_anotacion(str(tmp_path / "plantilla.jsonl"))
    txt = open(p, encoding="utf-8").read()
    for campo in ("rostro_px", "nitidez", "detectado", "genero_evento",
                  "evidencia", "identidad_real"):
        assert campo in txt
    # Con banco etiquetado mide recall por tamaño y nitidez (sin inventar).
    pasos = [
        {"id": "a", "rostro_px": 20, "nitidez": "borrosa", "detectado": True,
         "genero_evento": True, "evidencia": True, "identidad": "P1",
         "identidad_real": "P1"},
        {"id": "b", "rostro_px": 20, "nitidez": "borrosa", "detectado": True,
         "genero_evento": False, "evidencia": True},
    ]
    bp = tmp_path / "banco.jsonl"
    bp.write_text("\n".join(json.dumps(p) for p in pasos) + "\n",
                  encoding="utf-8")
    rep2 = oc.informe(str(tmp_path), 3, banco_path=str(bp))
    assert rep2["cobertura_medida"] is True
    assert rep2["banco"]["caras_visibles"] == 2
    assert rep2["banco"]["recall_por_tamano"]["<24"]["recall"] == 1.0
    assert rep2["banco"]["recall_por_nitidez"]["borrosa"]["recall"] == 1.0


# ===========================================================================
# C06 — CORRESPONDENCIA TEMPORAL: MODELO REAL DOCUMENTADO Y RECHAZO
# ===========================================================================

def test_C06_correspondencia_temporal_modelo_real_y_rechazo(tmp_path):
    from motor.stream_inference_worker import InferenceWorker

    # Documentacion viva del modelo real (no se presenta como recuperacion
    # histórica del instante exacto).
    doc = os.path.join("docs", "specs",
                       "52-correspondencia-temporal-hq-v48.md")
    assert os.path.isfile(doc), "falta la spec de correspondencia temporal"
    txt = open(doc, encoding="utf-8").read().lower()
    for token in ("fotograma principal", "no es recuperacion historica",
                  "huella", "unknown", "incompatible", "rechaz"):
        assert token in txt, f"spec de correspondencia incompleta: {token}"

    w = InferenceWorker.__new__(InferenceWorker)
    w.cfg = Config()
    w.frame_resolver = lambda *a: None
    cand = _cand(candidate_id="hq-15-1", frame_idx=1_000_001, ts=100.0,
                 source="hq_confirm")
    ctx = {"event_id": "e1", "session_key": "1:15:7", "ts": 100.0,
           "frame_id": "orig-1", "frame_idx": 7,
           "frame_sha256": "abc123", "frame_bytes": 1000,
           "frame_retrievable": True, "clock_domain": "captura",
           "hq_active": True, "camera_id": "15"}
    st, _ = w._hq_temporal_state(cand, ctx)
    assert st == "unknown"  # sin fuente real -> rechazo
    w.frame_resolver = lambda *a: {"ok": True, "sha256": "otro", "size": 999,
                                   "ts": 100.0, "clock_domain": "captura"}
    st2, _ = w._hq_temporal_state(cand, ctx)
    assert st2 in ("unknown", "incompatible")  # huella no coincide -> rechazo


def test_C01_hq_confirm_no_throttled_con_broker_ocupado_y_dedupe():
    """Con inferencia lenta el broker casi siempre tiene un candidato pendiente
    de la cámara; un hq_confirm con contexto válido NO debe descartarse por
    throttled (antes => 0 evaluaciones HQ). Se permite 1 por evento/sesión."""
    from motor.stream_runner import StreamRunner

    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_max_age_s = 10.0
    cfg.hq_open_timeout_ms = 8000
    cfg.hq_window_s = 3.0
    cfg.hq_keepalive_s = 20.0

    class _Buf:
        def push(self, *a, **k):
            pass

        def pin(self, *a, **k):
            return True

        def unpin(self, *a, **k):
            return True

    submitted = []

    class _Sup:
        def submit(self, worker, cand):
            submitted.append(cand)
            return SimpleNamespace(value="accepted")

    class _Broker:
        def pending_by_camera(self):
            return {"15": 3}

    rt = SimpleNamespace(buffer=_Buf(), worker=SimpleNamespace(),
                         spec=SimpleNamespace(local_id=1))
    r = StreamRunner.__new__(StreamRunner)
    r.broker = _Broker()
    r.supervisor = _Sup()
    r.broker_v2 = False
    r._runtime_for = lambda cam: rt
    r._capture_cfg = lambda: cfg
    ctx = {"event_id": "e1", "session_key": "1:15:7",
           "request_wall": time.time(), "ts": time.time()}
    r._on_hq_frame("15", 1, time.time(), b"\xff\xd8x\xff\xd9",
                   roi=(0.1, 0.1, 0.4, 0.4), context=dict(ctx))
    assert len(submitted) == 1 and submitted[0].source == "hq_confirm"
    # Mismo evento/sesión: el segundo se limita (no inunda).
    r._on_hq_frame("15", 1, time.time(), b"\xff\xd8x\xff\xd9",
                   roi=(0.1, 0.1, 0.4, 0.4), context=dict(ctx))
    assert len(submitted) == 1
    # Otro evento con contexto válido sí entra.
    ctx2 = dict(ctx, event_id="e2")
    r._on_hq_frame("15", 1, time.time(), b"\xff\xd8x\xff\xd9",
                   roi=(0.1, 0.1, 0.4, 0.4), context=ctx2)
    assert len(submitted) == 2


def test_C01_sesion_hq_se_cierra_al_caducar_contexto_sin_context_expired(
        tmp_path):
    """Sin contexto vigente no se siguen entregando fotogramas sin pase: la
    sesión se cierra (context_expired no crece) y no se reutiliza para otro."""
    from motor.core.hq_capture import HQCaptureManager

    cfg = Config()
    cfg.hq_capture_enabled = True
    cfg.hq_keepalive_s = 0.0
    cfg.hq_window_s = 1.0
    cfg.hq_open_timeout_ms = 100
    cfg.hq_assist_max_age_s = 1.0
    cfg.hq_cooldown_s = 0.0
    cfg.hq_fps = 50.0

    t = {"now": 1000.0}
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    entregas = []

    class _Cap:
        def start(self):
            pass

        def read_latest(self, timeout):
            t["now"] += 0.5
            return True, frame, t["now"], 0

        def stop(self):
            pass

    mgr = HQCaptureManager(
        on_frame=lambda cam, loc, ts, jpeg, roi, *a: entregas.append(
            (cam, a[0] if a else None)),
        cfg=cfg, opener=lambda url: _Cap(), clock=lambda: t["now"])
    ctx = {"event_id": "e1", "session_key": "1:15:7", "ts": t["now"]}
    assert mgr.request("15", 1, "rtsp://x/main",
                       roi=(0.1, 0.1, 0.5, 0.5), context=ctx) == "started"
    deadline = time.time() + 3.0
    while mgr.is_active("15") and time.time() < deadline:
        time.sleep(0.01)
    mgr.stop()
    snap = mgr.snapshot()
    assert not mgr.is_active("15"), "la sesion no se cerro al caducar el contexto"
    assert int(snap["stats"].get("context_expired", 0)) == 0
    assert all(c is not None for _cam, c in entregas), (
        "se entregaron fotogramas sin contexto tras caducar")


def test_C01_hq_face_region_hit_con_recorte_roi_demostrable(tmp_path):
    """El gestor HQ entrega un RECORTE del ROI (crop_roi), no el frame
    completo; la correspondencia debe demostrarse mapeando el centro de la
    cara por el ROI (antes same_framing_transform daba None y se rechazaba
    TODA confirmacion HQ en produccion)."""
    from motor.stream_inference_worker import InferenceWorker
    w = InferenceWorker.__new__(InferenceWorker)
    w.cfg = Config()
    ctx = {"bbox": (64, 48, 320, 240), "ref_size": [640, 480],
           "roi_norm": [0.1, 0.1, 0.5, 0.5],
           "crop_roi": [0.1, 0.1, 0.5, 0.5]}
    crop = np.zeros((432, 768, 3), dtype=np.uint8)  # ROI de un main 1920x1080
    face = SimpleNamespace(bbox=(384, 216, 500, 330))  # centrada en el crop
    assert w._hq_face_region_hit(face, ctx, crop) is True
    # Sin crop_roi y con aspecto distinto no se puede demostrar (None).
    ctx2 = {"bbox": (64, 48, 320, 240), "ref_size": [640, 480]}
    assert w._hq_face_region_hit(face, ctx2, crop) is None


def test_C01_peticiones_sucesivas_no_dejan_contexto_ambiguo():
    """Con trafico continuo, contextos de pases distintos no deben acumularse
    en la sesion caliente (active_context=None permanente => 0 HQ reales)."""
    from motor.core.hq_capture import HQCaptureManager
    cfg = Config()
    cfg.hq_capture_enabled = True
    cfg.hq_keepalive_s = 20.0
    cfg.hq_window_s = 3.0
    cfg.hq_open_timeout_ms = 8000
    cfg.hq_assist_max_age_s = 10.0
    cfg.hq_cooldown_s = 0.0
    cfg.hq_fps = 50.0
    t = {"now": 1000.0}

    class _Cap:
        def start(self):
            pass

        def read_latest(self, timeout):
            time.sleep(0.01)
            return False, None, 0.0, 0

        def stop(self):
            pass

    mgr = HQCaptureManager(on_frame=lambda *a, **k: None, cfg=cfg,
                           opener=lambda url: _Cap(),
                           clock=lambda: t["now"])
    c1 = {"event_id": "e1", "session_key": "1:15:1", "ts": 999.0}
    c2 = {"event_id": "e2", "session_key": "1:15:2", "ts": 999.5}
    assert mgr.request("15", 1, "rtsp://x/main",
                       roi=(0.1, 0.1, 0.4, 0.4), context=c1) == "started"
    assert mgr.request("15", 1, "rtsp://x/main",
                       roi=(0.2, 0.2, 0.5, 0.5), context=c2) == "active"
    sess = mgr._sessions.get("15")
    assert sess is not None
    act = sess.active_context(t["now"] + 1.0)
    assert act is not None and act.get("event_id") == "e2"
    assert int(mgr.snapshot()["stats"].get("context_replaced", 0)) == 1
    mgr.stop()
