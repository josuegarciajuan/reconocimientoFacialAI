"""V4/S02 — trazabilidad real de extremo a extremo y regresión de M1/M2.

Cubre: resultado explícito de intento en broker/worker, separación de
liberación administrativa / inferencia real / detección / conservación /
clasificación / errores, fallo posterior que no borra la inferencia, cierre
único en finally, callbacks duplicados, reemplazo, cohortes de eventos,
sombra, reinicio, reconciliación F13/auditoría y detector espía independiente.
"""
from __future__ import annotations

import dataclasses
import time
from types import SimpleNamespace

import numpy as np

from motor.audit import trace_e2e
from motor.core import capture_metrics as cm
from motor.core import diagnostics_f13 as d13
from motor.core.config import Config
from motor.core.evidence_spool import EvidenceSpool
from motor.core.identity_service import AutonomousIdentityService
from motor.core.inference_broker import (
    AttemptResult,
    CandidateBroker,
    SubmitResult,
)
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker
from motor.stream_service import StreamSupervisor


# ---------------------------------------------------------------------------
# Fixtures mínimos
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _cand(cid="e1:c0", event="e1", cam="14", idx=0, ts=1000.0, priority=0,
          quality=0.0):
    return FrameCandidate(
        candidate_id=cid, event_id=event, local_id=1, camera_id=cam,
        frame_idx=idx, frame_ts=ts, bucket_idx=0, priority=priority,
        quality=quality)


class RecordingSink:
    def __init__(self, status="applied"):
        self.calls = []
        self.status = status

    def apply(self, d):
        self.calls.append(d)
        return self.status

    def stats(self):
        return {"applied": len(self.calls)}


class FakeStore:
    def __init__(self, persons=None):
        self._p = dict(persons or {"P1": [[1.0, 0.0, 0.0, 0.0]]})
        self.added = []

    def persons(self):
        return list(self._p)

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self.added.append(cod)
        self._p.setdefault(cod, [])
        self._p[cod].extend([np.asarray(e, dtype=np.float32) for e in encodings])


@dataclasses.dataclass
class FakeFace:
    embedding: list
    bbox: tuple = (0, 0, 400, 400)
    det_score: float = 0.9


def _cfg():
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 2
    return cfg


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


def _worker_env(tmp_path, cands, *, analyze, decode=None, buffer_for=None,
                encode=None, clock=None, cfg=None, broker_max_age=30.0):
    clock = clock or (lambda: 1000.0)
    broker = CandidateBroker(max_items=64, max_per_camera=4,
                             max_frame_age_s=broker_max_age, clock=clock,
                             priority_v2=True)
    for c in cands:
        res = broker.submit(c)
        assert res is SubmitResult.ACCEPTED, res
    spool = EvidenceSpool(tmp_path)
    released = []

    def release(cand):
        released.append(cand.candidate_id)

    sup = StreamSupervisor(spool=spool, broker=broker, generation="g1",
                           release=release)
    cfg = cfg or _cfg()
    store = FakeStore()
    identity = AutonomousIdentityService(
        store, cfg,
        code_factory=iter(["NUEVA1", "NUEVA2", "NUEVA3"]).__next__)
    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=buffer_for or (lambda c: SimpleNamespace(jpeg=b"jpeg")),
        release=release, store=store, cfg=cfg,
        sink=RecordingSink(), identity=identity,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=analyze,
        decode_fn=decode or (lambda j: "img"),
        crop_fn=lambda img, f: b"crop",
        encode_fn=encode or (lambda img: b"cropbytes"),
        clock=clock,
    )
    w._released = released
    return w, broker, sup, released


# ---------------------------------------------------------------------------
# Broker: resultado explícito y M2
# ---------------------------------------------------------------------------


def test_broker_resultado_desconocido_no_cuenta_inferencia():
    clock = Clock()
    b = CandidateBroker(max_items=8, max_per_camera=2, max_frame_age_s=30.0,
                        clock=clock, priority_v2=True)
    c = _cand()
    assert b.submit(c) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    assert got.candidate_id == c.candidate_id
    b.complete(got)  # sin resultado: libera, NO es inferencia
    st = b.stats()
    assert st["attempts_unknown"] == 1
    assert st["inferences_real"] == 0
    assert st["attempts"] == {}
    assert st["first_candidate_processed"] == 0
    assert st["events_processed"] == 0
    assert st["events_lost"] == 1
    assert st["event_without_inference"] == 1


def test_broker_separa_todas_las_salidas_y_duplicado_de_callback():
    b = CandidateBroker(max_items=16, max_per_camera=4, max_frame_age_s=30.0,
                        clock=lambda: 1000.0, priority_v2=True)
    for i, res in enumerate([
        AttemptResult.DETECTOR_OK_FACES, AttemptResult.DETECTOR_OK_EMPTY,
        AttemptResult.STALE, AttemptResult.OUT_OF_ORDER,
        AttemptResult.MISSING_FRAME, AttemptResult.DECODE_ERROR,
        AttemptResult.DETECTOR_ERROR, AttemptResult.SHADOW,
        AttemptResult.REJECTED,
    ]):
        c = _cand(cid=f"e{i}:c0", event=f"e{i}", cam=str(14 + i))
        assert b.submit(c) is SubmitResult.ACCEPTED
        got, _ = b.pop_with_meta()
        b.complete(got, result=res)
        if i == 0:
            # Callback de finalización duplicado: no vuelve a contar.
            b.complete(got, result=res)
    st = b.stats()
    assert st["inferences_real"] == 2
    assert st["attempts"]["detector_ok_faces"] == 1
    assert st["attempts"]["detector_ok_empty"] == 1
    for k in ("stale", "out_of_order", "missing_frame", "decode_error",
              "detector_error", "shadow", "rejected"):
        assert st["attempts"][k] == 1
    assert st["duplicate_completions"] == 1
    assert st["events_processed"] == 2
    assert st["events_lost"] == 7
    assert st["completed"] == 9


def test_broker_grupo_con_fallo_parcial_y_evento_con_inferencia_real():
    b = CandidateBroker(max_items=16, max_per_camera=4, max_frame_age_s=30.0,
                        clock=lambda: 1000.0, priority_v2=True)
    c1 = _cand(cid="g:c0", event="g", cam="14", idx=0)
    c2 = _cand(cid="g:c1", event="g", cam="14", idx=1, priority=2)
    assert b.submit(c1) is SubmitResult.ACCEPTED
    assert b.submit(c2) is SubmitResult.ACCEPTED
    a, _ = b.pop_with_meta()
    b.complete(a, result=AttemptResult.DETECTOR_ERROR)
    assert b.stats()["events_processed"] == 0
    b2, _ = b.pop_with_meta()
    b.complete(b2, result=AttemptResult.DETECTOR_OK_EMPTY)
    st = b.stats()
    assert st["attempts"]["detector_error"] == 1
    assert st["attempts"]["detector_ok_empty"] == 1
    assert st["events_processed"] == 1
    assert st["event_without_inference"] == 0
    assert st["event_terminal_outcomes"]["con_inferencia_real"] == 1


def test_broker_cero_candidatos_evento_caducado_queda_pendiente_o_perdido():
    clock = Clock()
    b = CandidateBroker(max_items=8, max_per_camera=2, max_frame_age_s=30.0,
                        clock=clock, priority_v2=True)
    c = _cand(ts=1000.0)
    assert b.submit(c) is SubmitResult.ACCEPTED
    clock.advance(60.0)  # caduca en cola sin ser consumido
    evicted = b.prune()
    assert evicted and evicted[0][0] == c.candidate_id
    st = b.stats()
    assert st["first_candidate_expired"] == 1
    assert st["inferences_real"] == 0
    # La caducidad bruta del primer candidato queda como pendiente diferido.
    assert st["events_pending_recovery"] == 1
    assert st["events_processed"] == 0


def test_broker_reemplazo_y_duplicado_de_callback_mantiene_conteo_unico():
    b = CandidateBroker(max_items=8, max_per_camera=4, max_frame_age_s=30.0,
                        clock=lambda: 1000.0, priority_v2=True)
    c1 = _cand(cid="r:c0", event="r", idx=0, quality=0.2)
    assert b.submit(c1) is SubmitResult.ACCEPTED
    assert b.submit(_cand(cid="r:other", event="otro", cam="15"))
    # Un primer candidato mejor del mismo evento reemplaza al anterior.
    c2 = _cand(cid="r:c2", event="r", idx=2, priority=0, quality=0.9)
    assert b.submit(c2) is SubmitResult.ACCEPTED
    assert b.stats()["first_candidate_replaced"] == 1
    seen = set()
    while b.pending():
        got, _ = b.pop_with_meta()
        if got is None:
            break
        b.complete(got, result=AttemptResult.DETECTOR_OK_FACES)
        b.complete(got, result=AttemptResult.DETECTOR_OK_FACES)  # duplicado
        seen.add(got.candidate_id)
    st = b.stats()
    assert st["inferences_real"] >= 1
    assert st["inferences_real"] == st["attempts"]["detector_ok_faces"]
    assert st["duplicate_completions"] >= 1
    assert st["events_processed"] >= 1


def test_broker_sombra_y_reinicio_no_cuentan_inferencia():
    b = CandidateBroker(max_items=8, max_per_camera=2, max_frame_age_s=30.0,
                        clock=lambda: 1000.0, priority_v2=True)
    c = _cand()
    b.submit(c)
    # En sombra el candidato aún está en la cola (sin consumidor) y se completa.
    b.complete(c, result=AttemptResult.SHADOW)
    st = b.stats()
    assert st["attempts"]["shadow"] == 1
    assert st["inferences_real"] == 0
    assert st["events_processed"] == 0
    # Reinicio: un broker nuevo arranca sus contadores en cero.
    b2 = CandidateBroker(max_items=8, clock=lambda: 1000.0, priority_v2=True)
    assert b2.stats()["inferences_real"] == 0
    assert b2.stats()["attempts"] == {}


# ---------------------------------------------------------------------------
# Worker: salidas, detector espía, fallo posterior y tiempos
# ---------------------------------------------------------------------------


def test_worker_salidas_administrativas_no_cuentan_inferencia(tmp_path):
    # stale
    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="s", idx=0, ts=1.0)], analyze=lambda img: [],
        clock=lambda: 1000.0, broker_max_age=0.0)
    w.process_once()
    assert b.stats()["attempts"].get("stale") == 1
    assert b.stats()["inferences_real"] == 0
    assert w.inferences_real == 0
    # out_of_order: primero idx 10, luego idx 3
    cands = [_cand(cid="o1", event="o1", idx=10), _cand(cid="o2", event="o2", idx=3)]
    w, b, _, _ = _worker_env(tmp_path, cands, analyze=lambda img: [])
    w.process_once()
    w.process_once()
    assert b.stats()["attempts"].get("detector_ok_empty") == 1
    assert b.stats()["attempts"].get("out_of_order") == 1
    assert b.stats()["inferences_real"] == 1


def test_worker_missing_frame_y_decode_error(tmp_path):
    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="m", event="m")], analyze=lambda img: [],
        buffer_for=lambda c: None)
    w.process_once()
    st = b.stats()
    assert st["attempts"].get("missing_frame") == 1
    assert st["inferences_real"] == 0
    assert w.errors == 0

    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="d", event="d")], analyze=lambda img: [],
        decode=lambda j: None)
    w.process_once()
    st = b.stats()
    assert st["attempts"].get("decode_error") == 1
    assert st["inferences_real"] == 0


def test_worker_detector_error_vs_empty_vs_faces_y_fallo_posterior(tmp_path):
    # detector_error: excepción del detector (no se convierte en [])
    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="err", event="err")],
        analyze=lambda img: (_ for _ in ()).throw(RuntimeError("modelo caído")))
    assert w.process_once() == 0
    st = b.stats()
    assert st["attempts"].get("detector_error") == 1
    assert st["inferences_real"] == 0
    assert w.errors == 1

    # detector_ok_empty: [] válido sí es inferencia real (M2)
    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="emp", event="emp")], analyze=lambda img: [])
    assert w.process_once() == 0
    st = b.stats()
    assert st["attempts"].get("detector_ok_empty") == 1
    assert st["inferences_real"] == 1

    # detector_ok_faces: cara real
    face = FakeFace(_unit([1, 0, 0, 0]))
    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="fac", event="fac")], analyze=lambda img: [face])
    assert w.process_once() == 1
    st = b.stats()
    assert st["attempts"].get("detector_ok_faces") == 1
    assert st["inferences_real"] == 1

    # fallo posterior (encode/publicación): NO borra la inferencia real
    def boom(_img):
        raise RuntimeError("publicación rota")

    w, b, _, _ = _worker_env(
        tmp_path, [_cand(cid="post", event="post")],
        analyze=lambda img: [face], encode=boom)
    w.process_once()
    st = b.stats()
    assert st["attempts"].get("detector_ok_faces") == 1
    assert st["attempts_post_failure"] == 1
    assert st["inferences_real"] == 1
    assert w.attempt_post_failure == 1


def test_detector_espia_independiente_concuerda_con_m2(tmp_path):
    calls = {"faces": 0, "empty": 0, "error": 0}

    def spy(img):
        # Secuencia determinista independiente del worker.
        n = calls["faces"] + calls["empty"] + calls["error"]
        if n % 4 == 0:
            calls["error"] += 1
            raise RuntimeError("fallo espía")
        if n % 2 == 0:
            calls["empty"] += 1
            return []
        calls["faces"] += 1
        return [FakeFace(_unit([1, 0, 0, 0]))]

    cands = [_cand(cid=f"sp{i}", event=f"sp{i}", cam="14", idx=i)
             for i in range(12)]
    # Distintas cámaras/eventos para que el orden sea 0..11.
    cands = [dataclasses.replace(c, camera_id=str(14 + (i % 3)),
                                 event_id=f"sp{i}",
                                 candidate_id=f"sp{i}")
             for i, c in enumerate(cands)]
    w, b, _, _ = _worker_env(tmp_path, cands, analyze=spy)
    for _ in range(12):
        w.process_once()
    st = b.stats()
    assert calls["faces"] + calls["empty"] + calls["error"] == 12
    assert st["attempts"].get("detector_ok_faces", 0) == calls["faces"]
    assert st["attempts"].get("detector_ok_empty", 0) == calls["empty"]
    assert st["attempts"].get("detector_error", 0) == calls["error"]
    assert st["inferences_real"] == calls["faces"] + calls["empty"]
    assert w.inferences_real == calls["faces"] + calls["empty"]

    # Tiempos monotónicos y dominios de reloj declarados (agregados).
    att = w.stats()["attempts"]
    assert att["version"] == 2
    assert att["clock_domains"]["durations"] == "monotonic_perf_counter"
    for stage in ("wait_s", "read_s", "decode_s", "detect_s",
                  "handle_s", "publish_s", "total_s"):
        assert stage in att["timings_monotonic_s"]
        assert att["timings_monotonic_s"][stage]["n"] == 12


def test_supervisor_complete_with_propaga_resultado(tmp_path):
    b = CandidateBroker(max_items=8, clock=lambda: 1000.0, priority_v2=True)
    c = _cand()
    b.submit(c)
    got, _ = b.pop_with_meta()
    released = []
    sup = StreamSupervisor(spool=EvidenceSpool(tmp_path), broker=b,
                           generation="g1", release=released.append)
    sup.complete_with(released.append, got, result="detector_ok_empty")
    assert b.stats()["attempts"].get("detector_ok_empty") == 1
    assert b.stats()["inferences_real"] == 1


# ---------------------------------------------------------------------------
# Diagnóstico F13, captura y auditoría
# ---------------------------------------------------------------------------


def _status_s02():
    nu = time.time()
    return {
        "ts": nu - 2.0, "started_at": nu - 100.0, "elapsed_s": 98.0,
        "mode": "authority", "generation": "g-s02",
        "health": {"state": "ok", "capture_state": "ok",
                   "pipeline_state": "ok", "reasons": [],
                   "restart_required": False},
        "cameras": [{"camera_id": str(14 + i),
                     "frame_age_s": 1.0, "frames": 100, "events": 5,
                     "capture": {"state": "ok", "width": 1280,
                                 "height": 720}} for i in range(42)],
        "events": {"total": 20, "kept_evidence": 4},
        "candidates": {"accepted": 40, "replaced": 2, "stale": 1,
                       "shed": 0, "full": 0},
        "broker": {
            "pending": 0, "saturated": False,
            "events_created": 20, "events_processed": 19,
            "events_lost": 1, "events_pending_recovery": 0,
            "events_unresolved": 0,
            "first_candidate_created": 20, "first_candidate_processed": 19,
            "first_candidate_not_processed": 1,
            "first_candidate_expired": 1, "first_candidate_deferred": 0,
        },
        "hq": {"enabled": False},
        "inference": {
            "metrics_version": 2,
            "processed": 25, "faces": 30, "matches": 2, "provisional": 1,
            "reinforced": 0, "deferred": 1, "discarded": 2, "errors": 1,
            "latency_s": {"n": 5, "p50": 1.0, "p95": 2.0, "max": 3.0},
            "end_to_end_s": {"n": 5, "p50": 2.0, "p95": 3.0, "max": 4.0},
            "publication": {"applied": 3, "duplicates": 0, "errors": 0,
                            "evidence": {"written": 4}},
            "evidence_states": {"conservada": 4},
            "attempts": {
                "version": 2, "total": 25, "inferences_real": 19,
                "detector_ok": 19, "post_failure": 1, "errors": 1,
                "counters": {
                    "detector_ok_faces": 12, "detector_ok_empty": 7,
                    "stale": 1, "out_of_order": 1, "missing_frame": 1,
                    "decode_error": 1, "detector_error": 1, "shadow": 0,
                    "rejected": 1,
                },
                "timings_monotonic_s": {
                    "wait_s": {"n": 25, "p50": 0.01, "p95": 0.05,
                               "max": 0.2, "avg": 0.02}},
                "clock_domains": {"durations": "monotonic_perf_counter"},
            },
            "identity": {"discard_reasons": {}, "defer_reasons": {}},
            "rescue": {"queued": 0, "done": 0, "matched": 0, "rejected": 0,
                       "breaker_trips": 0},
        },
    }


def test_diagnostics_f13_attempts_versionado_y_ausente_es_desconocido():
    now = time.time()
    st = _status_s02()
    r = d13.normalize_resumen(st, "1", now)
    assert r["metrics_version"] == 2
    assert r["attempts"]["version"] == 2
    assert r["attempts"]["inferences_real"] == 19
    assert r["attempts"]["detector_ok"] == 19
    assert r["attempts"]["post_failure"] == 1
    assert r["attempts"]["counters"]["detector_ok_faces"] == 12
    assert r["attempts"]["timings_monotonic_s"]["wait_s"]["p95"] == 0.05
    tr = r["trace"]
    assert tr["eventos_con_inferencia_real"] == 19
    assert tr["eventos_sin_inferencia"] == 1
    assert tr["liberaciones_sin_inferencia"] == 6
    assert tr["inferencias_reales"] == 19

    # Estado antiguo sin bloque attempts: None + missing, nunca 0 inventado.
    old = _status_s02()
    old["inference"].pop("attempts")
    old["inference"].pop("metrics_version")
    r2 = d13.normalize_resumen(old, "1", now)
    assert r2["attempts"] is None
    assert r2["metrics_version"] is None
    assert "attempts" in r2["missing_fields"]
    assert r2["trace"]["inferencias_reales"] is None


def test_capture_metrics_publica_intentos_y_conciliacion():
    now = time.time()
    st = _status_s02()
    snap = cm.normalizar_snapshot(st, "1")
    assert snap["metrics_version"] == 2
    c = snap["contadores"]
    assert c["inference.attempts.inferences_real"] == 19
    assert c["inference.attempts.counters.detector_ok_faces"] == 12
    assert c["broker.events_processed"] == 19
    assert c["broker.events_lost"] == 1
    m = cm.resumen_metricas(c)
    assert m["inferencias_reales"] == 19
    assert m["intentos_detector_ok_faces"] == 12
    assert m["eventos_con_inferencia_real"] == 19
    assert snap["consumo_etapas"]["clock_domains"]["durations"] == \
        "monotonic_perf_counter"

    res = trace_e2e.conciliar_status(st, "1")
    assert res["metrics_version"] == 2
    sep = res["separaciones"]
    assert sep["inferencia_real"] == 19
    assert sep["detector_ok_faces"] == 12
    assert sep["detector_ok_empty"] == 7
    assert sep["errores_etapa"]["detector_error"] == 1
    assert sep["errores_etapa"]["post_failure"] == 1
    assert sep["liberacion_administrativa"] == 4  # stale+ooo+missing+rejected
    assert sep["cuadra"]["suma_counters_igual_total"] is True
    assert sep["cuadra"]["inferencia_real_igual_ok"] is True
    assert res["eventos"]["con_inferencia_real"] == 19
    assert res["eventos"]["ratio_con_inferencia_real"] == 0.95
    assert res["clasificacion"]["capturas_clasificadas"] == 3
    assert res["privacy"] == "solo_agregados"


def test_trace_e2e_ausente_no_inventa_y_formatea():
    res = trace_e2e.conciliar_status({}, "1")
    assert res["presente"] is False
    assert res["eventos"] is None and res["separaciones"] is None
    st = _status_s02()
    out = trace_e2e.conciliar_locales({"1": st, "3": st},
                                      ahora=time.time())
    assert out["resumen"]["camaras_presentes"] == 84
    txt = trace_e2e.formatear(out)
    assert "Trazabilidad extremo a extremo" in txt
    assert "inferencia real" in txt.lower() or "intentos:" in txt
