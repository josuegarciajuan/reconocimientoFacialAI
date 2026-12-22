"""RF V4.7 — pruebas de los defectos bloqueantes B01-B07 del objetivo de captura,
clasificación e integración (ojos, rf-oficina, rf-viavalentia).

Material sintético en directorios temporales. Se ejercitan componentes reales
(HQCaptureManager, StreamRunner._on_hq_frame, InferenceWorker, identidad,
sink, file_publisher, readback, monitorización, smoke, flags compartidos).
"""
from __future__ import annotations

import hashlib
import json
import os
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
         camera_id="15", event_id="e1", generation="g1"):
    return Observation(embedding=_unit(vec), sharpness=float(sharp),
                       det_score=float(det), face_side=float(side),
                       ts=float(ts), key=str(key), pose="frontal",
                       camera_id=camera_id, event_id=event_id,
                       generation=generation)


def _real_worker(cfg=None, tmp_path=None, sink=None, identity=None,
                 generation="g1", local_id=1):
    from motor.stream_inference_worker import InferenceWorker
    return InferenceWorker(
        broker=SimpleNamespace(pending=lambda: 0,
                               pending_by_camera=lambda: {}),
        supervisor=None, buffer_for=lambda *a: None,
        release=lambda *a: None, store=None, cfg=cfg or Config(), sink=sink,
        identity=identity,
        review_root=str(tmp_path) if tmp_path else None, local_id=local_id,
        generation=generation)


def _small_jpeg(w=64, h=48):
    import cv2
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :] = (10, 20, 30)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return buf.tobytes(), (h, w, 3)


# ===========================================================================
# B01 — RUTA HQ DIRECTA: el contexto sobrevive la apertura real del main
# ===========================================================================

def test_B01_contexto_hq_sobrevive_latencia_de_apertura():
    """La apertura del main tarda ~11,3 s p95; el contexto no puede caducar a
    los 3-11 s. Debe entregar el fotograma asociado al pase (no expirar 100 %).
    """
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
    clock = lambda: t["now"]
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
                # Simula latencia real de apertura del stream principal.
                t["now"] += 11.3
            t["now"] += 0.02
            return True, frame, t["now"], 0

        def stop(self):
            pass

    mgr = HQCaptureManager(
        on_frame=lambda cam, loc, ts, jpeg, roi, *a: entregas.append(
            (cam, a[0] if a else None)),
        cfg=cfg, opener=lambda url: _Cap(), clock=clock)

    ctx = {"event_id": "e1", "session_key": "1:15:7", "ts": 1000.0}
    res = mgr.request("15", 1, "rtsp://x/main", roi=(0.1, 0.1, 0.5, 0.5),
                      context=ctx)
    assert res in ("started", "active")
    deadline = time.time() + 3.0
    while len(entregas) < 2 and time.time() < deadline:
        time.sleep(0.01)
    mgr.stop()
    snap = mgr.snapshot()
    assert entregas, "no se entrego ningun fotograma"
    assert any(c is not None for _cam, c in entregas), (
        "el contexto caduco antes de la apertura real del main: "
        f"entregas={entregas} stats={snap['stats']}")
    assert not (int(snap["stats"].get("context_expired", 0))
                >= len(entregas) and entregas), (
        f"context_expired al 100 %: {snap['stats']}")


def test_B01_runner_vigencia_cubre_apertura_y_descarta_huerfanos():
    """_on_hq_frame: (1) no descarta por antigüedad si el fotograma llega tras
    la apertura real del main; (2) un fotograma sin contexto de pase se
    descarta de forma explícita (no se reutiliza como pase nuevo).
    """
    from motor.stream_runner import StreamRunner, hq_frame_max_age_s
    from motor.core.pipeline_contracts import FrameCandidate, CandidatePriority

    cfg = Config()
    cfg.hq_identity_assist = True
    cfg.hq_assist_max_age_s = 10.0
    cfg.hq_open_timeout_ms = 8000
    # La tolerancia debe cubrir la apertura del main (no solo 10 s).
    assert hq_frame_max_age_s(cfg) >= 18.0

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
            return {}

    rt = SimpleNamespace(buffer=_Buf(), worker=SimpleNamespace(),
                         spec=SimpleNamespace(local_id=1))
    r = StreamRunner.__new__(StreamRunner)
    r.broker = _Broker()
    r.supervisor = _Sup()
    r.broker_v2 = False
    r._runtime_for = lambda cam: rt
    r._capture_cfg = lambda: cfg

    # Contexto con latencia real de apertura (11,3 s desde la petición).
    ctx_ok = {"event_id": "e1", "session_key": "1:15:7", "ts": 1000.0,
              "request_wall": time.time() - 11.3, "roi_norm": [0.1, 0.1, 0.4, 0.4]}
    r._on_hq_frame("15", 1, time.time(), b"\xff\xd8x\xff\xd9",
                   roi=(0.1, 0.1, 0.4, 0.4), context=ctx_ok)
    assert len(submitted) == 1, "descarto el fotograma HQ por edad tras la apertura"
    assert submitted[0].source == "hq_confirm"

    # Fotograma sin contexto de pase -> descartado y contabilizado.
    n_antes = len(submitted)
    r._on_hq_frame("15", 1, time.time(), b"\xff\xd8x\xff\xd9",
                   roi=(0.1, 0.1, 0.4, 0.4), context=None)
    assert len(submitted) == n_antes, "fotograma huerfano reutilizado como pase nuevo"
    assert int(getattr(r, "_hq_orphan_discarded", 0)) >= 1


# ===========================================================================
# B02 — CORRESPONDENCIA TEMPORAL DEMOSTRABLE REAL (no auto-declarada)
# ===========================================================================

def _hq_candidate():
    from motor.core.pipeline_contracts import FrameCandidate
    return FrameCandidate(candidate_id="hq-15-1", event_id="e1", local_id=1,
                          camera_id="15", frame_idx=1_000_001,
                          frame_ts=100.0, bucket_idx=0, quality=0.0,
                          motion_ratio=0.0, priority=2)


def _ctx_hq_demostrable(sha="abc123", size=1000, ts=100.0):
    return {
        "event_id": "e1", "session_key": "1:15:7", "ts": ts,
        "frame_id": "orig-1", "frame_idx": 7,
        "frame_sha256": sha, "frame_bytes": size,
        "frame_retrievable": True, "clock_domain": "captura",
        "hq_active": True, "camera_id": "15",
    }


def test_B02_metadatos_autodeclarados_no_demuestran(tmp_path):
    w = _real_worker(Config(), tmp_path)
    cand = _hq_candidate()
    # Sin fuente real de recuperación: aunque la auto-declaración diga True,
    # NO es correspondencia demostrada.
    st, why = w._hq_temporal_state(cand, _ctx_hq_demostrable())
    assert st == "unknown", f"autodeclaracion aceptada como demostrada ({why})"
    # Con un resolvedor real que devuelve el fotograma y su hash correcto.
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "abc123", "size": 1000, "ts": 99.9,
        "clock_domain": "captura"}
    st2, why2 = w._hq_temporal_state(cand, _ctx_hq_demostrable())
    assert st2 == "demonstrated", why2
    # Fotograma perdido (ya no recuperable del buffer/retro) -> unknown.
    w.frame_resolver = lambda *a: {"ok": False}
    st3, _ = w._hq_temporal_state(cand, _ctx_hq_demostrable())
    assert st3 == "unknown"
    # Hash/bytes no coinciden con el fotograma recuperado -> rechazo.
    w.frame_resolver = lambda *a: {
        "ok": True, "sha256": "otro", "size": 1000, "ts": 99.9,
        "clock_domain": "captura"}
    st4, _ = w._hq_temporal_state(cand, _ctx_hq_demostrable())
    assert st4 in ("unknown", "incompatible")
    # Reloj desconocido -> unknown.
    w.frame_resolver = lambda *a: {
        "ok": True, "sha256": "abc123", "size": 1000, "ts": 99.9,
        "clock_domain": "captura"}
    st5, _ = w._hq_temporal_state(cand, dict(_ctx_hq_demostrable(),
                                             clock_domain="desconocido"))
    assert st5 == "unknown"


def test_B02_consumidor_real_rechaza_sin_fuente_y_confirma_con_fuente(tmp_path):
    """El consumidor real (worker._handle) rechaza temporal unknown y no toca
    identidad; con correspondencia real demostrada evalúa la confirmación."""
    from motor.core.pipeline_contracts import FrameCandidate
    import motor.stream_inference_worker as siw

    v = np.asarray([20.0, 0.0, 0.0, 0.0], dtype=np.float32)
    store = _MiniStore({"P1": [v]})
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    cfg.identity_min_sharpness = 0.0
    svc = AutonomousIdentityService(
        store, cfg, clock=lambda: 100.0,
        hq_ledger_path=str(tmp_path / "ledger.json"))
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    w = _real_worker(cfg, tmp_path, identity=svc)
    face = SimpleNamespace(embedding=v, bbox=(100, 100, 300, 300),
                           det_score=0.99, pose=None)
    img = np.zeros((480, 640, 3), dtype=np.uint8)

    def _cand():
        return FrameCandidate(
            candidate_id="hq-15-1", event_id="e1", local_id=1,
            camera_id="15", frame_idx=1_000_001, frame_ts=100.0,
            bucket_idx=0, quality=0.0, motion_ratio=0.0, priority=2,
            source="hq_confirm", hq_context={})

    ctx = _ctx_hq_demostrable()
    w._handle(_cand(), img, face, 0, hq_confirm=dict(ctx))
    assert int(w.hq_assist_temporal_rejected) >= 1
    assert svc.hq_confirm_confirmed == 0
    assert not svc._hq_confirm_seen and not svc._hq_confirm_pending
    # Ahora con fuente real verificable.
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "abc123", "size": 1000, "ts": 99.9,
        "clock_domain": "captura"}
    w._handle(_cand(), img, face, 0, hq_confirm=dict(ctx))
    # V4.9: hq_assist_requests cuenta SOLO intentos reales de identidad (justo
    # antes de confirm_with_hq); un rechazo temporal previo NO es un request.
    # La expectativa V4.7 `>= 2` (y `rejected == 1` por el temporal) codificaba
    # la semántica anterior y se corrige aquí.
    assert int(w.hq_assist_requests) >= 1
    assert int(w.hq_assist_temporal_rejected) == 1
    # La confirmacion llego a evaluarse en identidad (sin rechazo temporal):
    # el servicio la evaluo y el fallo de publicacion (sin sink) la libero.
    assert svc.hq_confirm_temporal_rejected == 0
    assert (svc.hq_confirm_failed + svc.hq_confirm_confirmed
            + svc.hq_confirm_rejected + svc.hq_confirm_duplicates
            + (1 if svc._hq_confirm_seen else 0)) >= 1


# ===========================================================================
# B03 — MONITORIZACIÓN _start_epoch_min compatible con systemd 249
# ===========================================================================

def test_B03_start_epoch_min_systemd_249_y_generacion_estable(monkeypatch):
    from motor.core import capture_metrics as cm

    calls = []

    class _R:
        def __init__(self, out="", rc=0):
            self.stdout = out
            self.returncode = rc
            self.stderr = ""

    def fake_run(cmd, *a, **k):
        calls.append(list(cmd))
        if "systemctl" in cmd[0]:
            if "--timestamp=unix" in cmd:
                # systemd 249 no lo soporta.
                return _R("", rc=1)
            # Nuevo path: ActiveEnterTimestamp en formato texto.
            return _R("Mon 2026-12-21 20:31:12 CET\n")
        if "date" in cmd[0]:
            return _R("1797881472\n")
        return _R("")

    monkeypatch.setattr(cm.subprocess, "run", fake_run)
    val = cm._start_epoch_min(["rf-live"])
    assert val is not None and abs(val - 1797881472) < 2, f"valor={val}"
    assert not any("--timestamp=unix" in c for c in calls), (
        "se sigue usando --timestamp=unix (invalido en systemd 249)")

    # Generación estable entre muestras mientras el servicio no cambia.
    monkeypatch.setattr(cm, "_systemctl_activos", lambda s: ["rf-live"])
    monkeypatch.setattr(cm, "_start_epoch_min", lambda s: val)
    monkeypatch.setattr(cm, "_git_sha", lambda r: "deadbeef")
    monkeypatch.setattr(cm, "metricas_clasico_php",
                        lambda ruta, local, **k: {"fotos": 1, "personas": 1,
                                                  "estancias": 1,
                                                  "avistamientos": 1})
    (tmp_path_w := None)
    import tempfile
    d = tempfile.mkdtemp()
    open(os.path.join(d, "ws.php"), "w").write("<?php")
    st1 = cm.descubrir_estado_clasico(d, "1")
    st2 = cm.descubrir_estado_clasico(d, "1")
    assert st1["generation"] == st2["generation"], (
        f"generacion inestable: {st1['generation']} != {st2['generation']}")


# ===========================================================================
# B04 — EVIDENCIAS Y READBACK (frame_shape, ubicación final, sidecars)
# ===========================================================================

def _apply_ctx(frame, frame_shape, crop=b"\xff\xd8crop\xff\xd9"):
    from motor.stream_inference_worker import file_publisher  # noqa: F401
    return {
        "event_id": "e1", "session_key": "1:15:7", "camera_id": "15",
        "local_id": 1, "ts": 100.0, "frame_idx": 1,
        "rep_key": "pub-ev-1", "crop": crop, "frame": frame,
        "frame_shape": frame_shape, "bbox": [1, 1, 10, 10],
        "side": 120.0, "sharpness": 300.0, "det_score": 0.99,
        "source": "hq", "pose": "frontal",
    }


def test_B04_frame_shape_llega_al_sidecar_y_readback_ok(tmp_path):
    from motor.local_publication_sink import PublicationSink
    from motor.stream_inference_worker import file_publisher
    from motor.core.identity_service import IdentityDecision
    from motor.core import evidence_readback as er

    frame, shape = _small_jpeg(80, 60)
    pub = file_publisher(str(tmp_path))
    sink = PublicationSink(str(tmp_path / "sink.jsonl"), pub, "g1")
    w = _real_worker(Config(), tmp_path, sink=sink)
    dec = IdentityDecision("match", "match", person="P1", session_key="1:15:7")
    ctx = _apply_ctx(frame, shape)
    ctx["foto_id"] = "fid1"
    st = w._apply_decision(dec, ctx)
    assert st == "applied"
    ev_dir = tmp_path / "motor" / "photo_evidence" / "1" / "15"
    sc = ev_dir / "fid1.jpg.json"
    assert sc.is_file(), "sidecar de evidencia ausente"
    data = json.loads(sc.read_text(encoding="utf-8"))
    assert data.get("width") == 80 and data.get("height") == 60, (
        f"frame_shape no llego al sidecar: {data}")
    res = er.readback_evidence(str(tmp_path), 1, "15", "fid1",
                               sidecar_path=str(sc),
                               expected_sha256=hashlib.sha256(frame).hexdigest(),
                               expected_min_bytes=1)
    assert res["ok"], res
    assert int(w.evidence_readback_ok) >= 1


def test_B04_readback_acepta_ubicacion_final_tras_ingesta(tmp_path):
    """clasificadorV2 mueve el JPEG a admin/fotos_originales/<id>.jpg; el
    readback debe aceptar la ubicación final y no dar falso jpeg_ausente."""
    from motor.core import evidence_readback as er

    frame, shape = _small_jpeg(80, 60)
    local, cam, corr = 1, "15", "corr9"
    ev_dir = tmp_path / "motor" / "photo_evidence" / str(local) / cam
    ev_dir.mkdir(parents=True, exist_ok=True)
    final_dir = tmp_path / "admin" / "fotos_originales"
    final_dir.mkdir(parents=True, exist_ok=True)
    # Estado post-ingesta: el JPEG y el sidecar se movieron a la ubicación final.
    final_jpg = final_dir / "123.jpg"
    final_jpg.write_bytes(frame)
    final_sc = final_dir / "123.jpg.json"
    final_sc.write_text(json.dumps({"foto_id": 123, "identificador_unico": corr,
                                    "evidence_version": 1, "width": 80,
                                    "height": 60}), encoding="utf-8")
    # Índice de ingesta correlation -> final.
    idx = tmp_path / "motor" / "photo_evidence" / "final_index.json"
    idx.write_text(json.dumps({"entries": {corr: {
        "foto_id": 123, "path": "admin/fotos_originales/123.jpg"}}}),
        encoding="utf-8")
    # No debe quedar sidecar huerfano en photo_evidence.
    assert not list(ev_dir.glob("*.jpg.json"))
    res = er.readback_evidence(
        str(tmp_path), local, cam, corr,
        expected_sha256=hashlib.sha256(frame).hexdigest(),
        expected_min_bytes=1,
        expected_dimensions=(80, 60))
    assert res["ok"], res
    assert res.get("location") == "final"
    # Archivo ausente -> fallo real.
    final_jpg.unlink()
    res2 = er.readback_evidence(
        str(tmp_path), local, cam, corr,
        expected_sha256=hashlib.sha256(frame).hexdigest())
    assert not res2["ok"] and res2["reason"] == "jpeg_ausente"


def test_B04_php_ingesta_mueve_jpeg_y_sidecar_sin_huerfanos(tmp_path):
    """La ingesta PHP mueve el JPEG y su .jpg.json a la ubicación final; no
    deja sidecars huérfanos en photo_evidence y actualiza el índice."""
    script = r'''
    $root = $argv[1];
    define("RUTA_PROYECTO", $root);
    require $argv[2];
    $local="1"; $cam="15"; $corr="corrX";
    $ev = $root . "/motor/photo_evidence/$local/$cam";
    @mkdir($ev, 0775, true);
    @mkdir($root . "/admin/fotos_originales", 0775, true);
    $jpeg = base64_decode("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wAARCAA8AFADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKAP/Z");
    file_put_contents("$ev/$corr.jpg", $jpeg);
    file_put_contents("$ev/$corr.jpg.json", json_encode(["foto_id"=>$corr,
        "evidence_version"=>1,"width"=>80,"height"=>60,"identificador_unico"=>$corr]));
    $ok = ingest_photo_original(123, $corr, $local, $cam);
    echo json_encode([
      "ok" => $ok,
      "final_jpg" => is_file($root."/admin/fotos_originales/123.jpg"),
      "final_sc" => is_file($root."/admin/fotos_originales/123.jpg.json"),
      "staging_jpg" => is_file("$ev/$corr.jpg"),
      "staging_sc" => is_file("$ev/$corr.jpg.json"),
      "index" => is_file($root."/motor/photo_evidence/final_index.json"),
    ]);
    '''
    import subprocess
    r = subprocess.run(["php", "-r", script, str(tmp_path),
                        os.path.abspath("libs/photo_images.php")],
                       capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["ok"] and out["final_jpg"] and out["final_sc"]
    assert not out["staging_jpg"], "JPEG no movido"
    assert not out["staging_sc"], "sidecar .jpg.json huerfano en photo_evidence"
    assert out["index"], "indice de ingesta no escrito"


# ===========================================================================
# B05 — IDEMPOTENCIA HQ: tombstone terminal durable y decision None resuelto
# ===========================================================================

def test_B05_terminal_error_durable_no_reconfirma(tmp_path):
    v = _unit([1, 0, 0, 0])
    ledger = str(tmp_path / "hq_ledger.json")
    cfg = Config()
    cfg.hq_confirm_max_retries = 2
    store = _MiniStore({"P1": [v]})
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0,
                                    hq_ledger_path=ledger)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    svc._sessions["1:15:7"] = [s]
    o = _obs(v, side=140.0, sharp=400.0)
    key = "e1:999:1:15:7"
    r = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                            local_id=1, camera_id="15",
                            idempotency_key=key)
    assert r["status"] == "confirmed"
    terminal = None
    for _ in range(4):
        res = svc.release_hq_confirmation(key, applied=False, reason="error")
        if res.get("state") == "terminal_error":
            terminal = res
            break
    assert terminal is not None and terminal["state"] == "terminal_error"
    # Reintento con la misma clave: NO puede volver a confirmarse/publicarse.
    r2 = svc.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                             local_id=1, camera_id="15",
                             idempotency_key=key)
    assert r2["status"] != "confirmed", "clave terminal volvio a confirmarse"
    assert r2.get("decision") is None
    # Tras reinicio (mismo ledger durable) sigue terminal.
    svc2 = AutonomousIdentityService(store, cfg, clock=lambda: 100.0,
                                     hq_ledger_path=ledger)
    s2 = _Session(key="1:15:7", local_id=1, camera_id="15",
                  created=90.0, last=99.0, event_id="e1", generation="g1")
    s2.person = "P1"
    svc2._sessions["1:15:7"] = [s2]
    r3 = svc2.confirm_with_hq(o, session_key="1:15:7", event_id="e1",
                              local_id=1, camera_id="15",
                              idempotency_key=key)
    assert r3["status"] != "confirmed", "tombstone no persistio entre reinicios"


def test_B05_confirmed_sin_decision_se_resuelve_sin_dejar_pending(tmp_path):
    from motor.core.pipeline_contracts import FrameCandidate
    import motor.stream_inference_worker as siw

    v = np.asarray([20.0, 0.0, 0.0, 0.0], dtype=np.float32)
    store = _MiniStore({"P1": [v]})
    ledger = str(tmp_path / "hq_ledger.json")
    cfg = Config()
    cfg.stream_hq_enabled = False
    cfg.pending_pool_cross_camera = False
    cfg.stream_torso_enabled = False
    cfg.best_photo_v3 = False
    cfg.identity_min_sharpness = 0.0
    svc = AutonomousIdentityService(store, cfg, clock=lambda: 100.0,
                                    hq_ledger_path=ledger)
    s = _Session(key="1:15:7", local_id=1, camera_id="15",
                 created=90.0, last=99.0, event_id="e1", generation="g1")
    s.person = "P1"
    s.published_rank = (1e18, 1e18)  # sin mejora -> decision=None
    svc._sessions["1:15:7"] = [s]
    w = _real_worker(cfg, tmp_path, identity=svc)
    w.frame_resolver = lambda local, cam, fid, fidx: {
        "ok": True, "sha256": "abc123", "size": 1000, "ts": 99.9,
        "clock_domain": "captura"}
    face = SimpleNamespace(embedding=v, bbox=(100, 100, 300, 300),
                           det_score=0.99, pose=None)
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    cand = FrameCandidate(
        candidate_id="hq-15-1", event_id="e1", local_id=1,
        camera_id="15", frame_idx=1_000_001, frame_ts=100.0,
        bucket_idx=0, quality=0.0, motion_ratio=0.0, priority=2,
        source="hq_confirm", hq_context={})
    ctx = _ctx_hq_demostrable()
    w._handle(cand, img, face, 0, hq_confirm=dict(ctx))
    idem = "e1:1000001:1:15:7"
    assert idem not in svc._hq_confirm_pending, (
        "decision=None dejo la clave pending para siempre")
    assert svc._hq_confirm_seen.get(idem) == "applied", (
        "decision=None no quedo resuelto de forma durable")
    assert int(getattr(w, "hq_assist_no_change", 0)) >= 1


# ===========================================================================
# B06 — SMOKE: tolerancia de arranque y flags efectivos reales en ojos
# ===========================================================================

def test_B06_smoke_tolerancia_estrecha_y_flags_proceso_real():
    smoke = open("deploy/smoke_v44.sh", encoding="utf-8").read()
    # Ya no puede aceptar procesos arrancados hasta 5 min antes del marcador.
    assert "- 300" not in smoke, "smoke sigue tolerando 300 s"
    assert "RESTART_TS" in smoke or "restart_ts" in smoke, (
        "smoke no usa la marca de reinicio previo")
    # Los flags de ojos deben salir del proceso real (runtime_flags), no solo
    # de Config.from_env.
    assert "runtime_flags" in smoke, (
        "smoke no verifica flags efectivos del proceso real en ojos")
    # Deploy escribe la marca de reinicio previo para una comparacion exacta.
    prod = open("deploy/deploy_prod.sh", encoding="utf-8").read()
    ojos = open("deploy/ojos/deploy_ojos.sh", encoding="utf-8").read()
    assert "RESTART_TS" in prod and "RESTART_TS" in ojos


def test_B06_runtime_flags_proceso_real(tmp_path):
    from motor.core import runtime_flags as rf
    from motor.core.config import Config
    path = rf.write_runtime_flags(
        str(tmp_path), role="clasificador", pid=os.getpid(),
        config=Config(), extra={"RF_AE_ENABLED": True})
    assert os.path.isfile(path)
    data = rf.read_runtime_flags(str(tmp_path), alive_only=True)
    assert data["alive"] is True and data["pid"] == int(os.getpid())
    assert data["flags"]["hq_identity_assist"] in (0, 1, True, False)
    assert data["flags"]["ae_enabled"] in (1, True)
    # Un pid muerto no se considera proceso real vivo.
    path2 = rf.write_runtime_flags(
        str(tmp_path), role="muerto", pid=999999, config=Config())
    assert os.path.isfile(path2)
    data2 = rf.read_runtime_flags(str(tmp_path), role="muerto",
                                 alive_only=True)
    assert data2.get("alive") is not True


# ===========================================================================
# B07 — CAPTURA DE CARAS PEQUEÑAS/LEJANAS/BORROSAS: activación y trabajo real
# ===========================================================================

def test_B07_componentes_activos_en_configuracion_compartida():
    """Los componentes de captura quedan activados en la configuración
    compartida (units systemd, sin listas por cámara) y en los flags base."""
    for unit in ("deploy/systemd/rf-stream.service",
                 "deploy/systemd/rf-stream-viavalentia.service"):
        txt = open(unit, encoding="utf-8").read()
        for flag in ("RF_MULTISCALE_DETECT", "RF_AE_ENABLED", "RF_AE",
                     "RF_F4_RETRO_BUFFER", "RF_RESCUE", "RF_RESCUE_FUSION"):
            hits = [ln for ln in txt.splitlines()
                    if ln.strip().startswith("Environment=" + flag + "=")]
            assert hits, f"{unit}: falta {flag}"
            val = hits[-1].split("=", 2)[-1].strip().strip('"')
            assert val in ("1", "true", "yes", "on"), (
                f"{unit}: {flag}={val} no activado")
        assert "RF_AE_SHADOW=0" in txt
        assert "RF_KEEP_LOW_QUALITY=1" in txt
        assert "RF_PRESERVE_NATIVE_RESOLUTION=1" in txt
        assert "RF_BEST_PHOTO_V3=1" in txt
    # Política global: el módulo de rescate resuelve activo por defecto en la
    # configuración compartida (no depende de .env ni listas por cámara).
    cfg = Config()
    assert bool(cfg.rescue_fusion) is True


def test_B07_multiescala_recupera_cara_pequena_sin_tocar_original(tmp_path,
                                                                  monkeypatch):
    """Una cara pequeña/lejana se recupera en una región no resuelta mediante
    el pipeline multiescala real; el original no se modifica."""
    from motor.core.multiscale_detector import (MultiscaleConfig,
                                                StagedMultiscalePipeline,
                                                new_faces)

    class _Face:
        def __init__(self, bbox, score=0.9):
            self.bbox = tuple(float(v) for v in bbox)
            self.det_score = float(score)
            self.kps = None

    img = np.zeros((480, 640, 3), dtype=np.uint8)
    # Cara grande inicial ya detectada.
    inicial = [_Face((10, 10, 130, 130))]

    # El detector no ve la cara pequeña en la imagen completa; cuando se le
    # pasa una región recortada/ampliada, sí la detecta en su interior.
    def _det(im):
        h, w = im.shape[:2]
        if (h, w) == (480, 640):
            return []
        return [_Face((w * 0.3, h * 0.3, w * 0.3 + 24, h * 0.3 + 24))]

    cfg = MultiscaleConfig(enabled=True, max_regions=2, max_tiles=4,
                           min_motion_indication=0.0,
                           stages=("body", "multiscale"))
    pipe = StagedMultiscalePipeline(_det, cfg, detector_high=_det,
                                    budget=lambda p: True)
    from motor.core.face_body_association import Region
    regions = [Region(bbox=(0.4, 0.4, 0.9, 0.9), kind="body")]
    antes = img.copy()
    res = pipe.run(img, initial_faces=inicial, regions=regions)
    assert np.array_equal(img, antes), "el pipeline muto el original"
    nuevas = new_faces(inicial, res.faces)
    assert nuevas, "multiescala no recupero la cara pequena de la region"


def test_F09_banco_etiquetado_mide_recall_y_sin_banco_no_inventa(tmp_path):
    """Sin banco humano declara cobertura NO medida; con banco sintetico mide
    recall por tamano/nitidez, evidencia perdida e identidad."""
    from motor.audit import objetivo_cobertura as oc
    rep0 = oc.informe(str(tmp_path), 1, banco_path=None)
    assert rep0["cobertura_medida"] is False
    assert "NO esta medida" in rep0["motivo"]
    assert rep0["banco"] is None
    pasos = [
        {"id": "p1", "rostro_px": 20, "nitidez": "borrosa", "detectado": True,
         "genero_evento": True, "evidencia": True, "identidad": "P1",
         "identidad_real": "P1"},
        {"id": "p2", "rostro_px": 20, "nitidez": "borrosa", "detectado": False,
         "genero_evento": False, "evidencia": False},
        {"id": "p3", "rostro_px": 70, "nitidez": "nitida", "detectado": True,
         "genero_evento": True, "evidencia": False,
         "evidencia_perdida_motivo": "cola_caducada", "identidad": "P2",
         "identidad_real": "P1", "duplicado": True},
    ]
    bp = tmp_path / "banco.jsonl"
    bp.write_text("\n".join(json.dumps(p) for p in pasos) + "\n",
                  encoding="utf-8")
    rep = oc.informe(str(tmp_path), 1, banco_path=str(bp))
    assert rep["cobertura_medida"] is True
    b = rep["banco"]
    assert b["caras_visibles"] == 3 and b["caras_detectadas"] == 2
    assert b["recall_por_tamano"]["<24"]["recall"] == 0.5
    assert b["recall_por_tamano"][">=56"]["recall"] == 1.0
    assert b["recall_por_nitidez"]["borrosa"]["recall"] == 0.5
    assert b["evidencia_perdida"] == 1
    assert b["evidencia_perdida_por_motivo"]["cola_caducada"] == 1
    assert b["identidad"]["correctas"] == 1
    assert b["identidad"]["falsas_asignaciones"] == 1
    assert b["identidad"]["duplicados"] == 1
    p = oc.plantilla_anotacion(str(tmp_path / "plantilla.jsonl"))
    assert os.path.isfile(p)


def test_B07_mejora_adaptativa_conserva_original_real():
    """El realce adaptativo devuelve derivados etiquetados sin sobrescribir el
    original real (separación estricta original/derivado)."""
    from motor.core import adaptive_enhancement as ae
    img = np.zeros((120, 120, 3), dtype=np.uint8)
    img[40:80, 40:80] = (150, 150, 150)  # bajo contraste
    antes = img.copy()
    res = ae.enhance(img, config=ae.AdaptiveEnhancementConfig())
    assert np.array_equal(img, antes), "se modifico el original"
    assert np.array_equal(res.original, antes), "original alterado en el resultado"
    # Cualquier derivado es una copia distinta y etiquetada (no sustituye).
    for d in res.derivatives:
        assert d.image.shape == img.shape
        assert getattr(d, "treatment", "") != ""
