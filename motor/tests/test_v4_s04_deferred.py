"""V4/S04 — transferencia y consumo real de diferidos (F3).

Cubre el ciclo completo productor -> cola diferida -> consumidor -> resultado
terminal -> liberación única, con copia inmutable del JPEG, presupuesto real,
TTL, reutilización de la cola (512/513), carreras, cierre/diario y publicación
idempotente sobre la evidencia original.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from motor.core.config import Config
from motor.core.evidence_spool import EvidenceSpool
from motor.core.identity_service import AutonomousIdentityService
from motor.core.inference_broker import (
    AttemptResult,
    CandidateBroker,
    SubmitResult,
)
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_inference_worker import InferenceWorker
from motor.stream_service import StreamSupervisor


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _cand(cid, event=None, cam="14", idx=0, ts=990.0, priority=0,
          quality=0.0):
    return FrameCandidate(
        candidate_id=str(cid), event_id=str(event or f"ev-{cid}"),
        local_id=1, camera_id=str(cam), frame_idx=int(idx),
        frame_ts=float(ts), bucket_idx=0, priority=int(priority),
        quality=float(quality))


def _base_broker(clock, **kw):
    base = dict(max_items=64, max_per_camera=4, max_frame_age_s=1.0,
                priority_v2=True, clock=clock)
    base.update(kw)
    return CandidateBroker(**base)


def _unique_event_specs(n, base=0):
    for i in range(base, base + n):
        yield i, _cand(f"c{i}", event=f"ev{i}", cam=str(i % 42))


# ---------------------------------------------------------------------------
# 512 / 513, drenaje y reutilización de la cola
# ---------------------------------------------------------------------------


def test_cola_diferida_512_intento_513_drenaje_y_reutilizacion():
    clock = Clock()
    payloads = {}
    b = _base_broker(clock, deferred_max=512,
                     frame_reader=lambda c: payloads.get(c.candidate_id))
    for i, c in _unique_event_specs(512):
        payloads[c.candidate_id] = b"J" * (100 + (i % 50))
        # Stale al submit -> se difiere directamente con copia inmutable.
        assert b.submit(c) is SubmitResult.STALE
    st = b.stats()
    assert st["deferred_pending"] == 512
    assert st["first_candidate_deferred"] == 512

    # Intento 513: no se aumenta la capacidad, se rechaza con causa.
    _, c513 = next(_unique_event_specs(1, 512))
    payloads[c513.candidate_id] = b"X" * 100
    assert b.submit(c513) is SubmitResult.STALE
    st = b.stats()
    assert st["deferred_pending"] == 512
    assert st["deferred_rejected"] == 1
    assert st["drop_reasons"].get("deferred_capacity") == 1
    assert st["deferred_budget_denied"] == 0

    # Drenar y cerrar cada referencia una sola vez.
    seen = set()
    for _ in range(512):
        entry = b.take_deferred()
        assert entry is not None
        cid = entry["candidate_id"]
        assert cid not in seen
        seen.add(cid)
        assert entry["payload"] == payloads[cid]
        assert b.complete_deferred(cid, result=AttemptResult.DETECTOR_OK_EMPTY)
    assert len(seen) == 512
    st = b.stats()
    assert st["deferred_pending"] == 0 and st["deferred_inflight"] == 0
    assert st["deferred_bytes_queued"] == 0
    assert st["deferred_consumed"] == 512
    assert st["deferred_completed_real"] == 512
    assert b.take_deferred() is None

    # Cierre duplicado: no cuenta dos veces.
    last = next(iter(seen))
    assert b.complete_deferred(last,
                               result=AttemptResult.DETECTOR_OK_EMPTY) is False
    assert b.stats()["deferred_duplicate_completions"] >= 1

    # La cola se puede reutilizar tras drenar.
    _, nc = next(_unique_event_specs(1, 1000))
    payloads[nc.candidate_id] = b"Y" * 77
    assert b.submit(nc) is SubmitResult.STALE
    assert b.stats()["deferred_pending"] == 1


def test_copia_inmutable_sobrevive_a_liberar_pin_y_evictar_buffer():
    clock = Clock()
    buf = StreamRingBuffer(max_seconds=60.0, max_bytes=4 * 1024 * 1024)
    released = []

    class WorkerFake:
        def __init__(self, buffer):
            self.buffer = buffer

        def release_candidate(self, cand):
            self.buffer.unpin(cand.frame_idx)
            released.append(cand.candidate_id)

    worker = WorkerFake(buf)
    b = CandidateBroker(
        max_items=8, max_per_camera=4, max_frame_age_s=1.0,
        priority_v2=True, clock=clock,
        frame_reader=lambda c: (buf.get(c.frame_idx).jpeg
                                if buf.get(c.frame_idx) else None))
    sup = StreamSupervisor(spool=None, broker=b, generation="g",
                           release=worker.release_candidate)
    b.on_evict = sup.drop_evicted

    content = b"REAL-JPEG-CONTENT-1234567890" * 3
    buf.push(1, 1000.0, content)
    assert buf.pin(1)
    c = _cand("c-pin", event="ev-pin", idx=1, ts=1000.0)
    assert sup.submit(worker, c) is SubmitResult.ACCEPTED
    # Caduca en la cola inmediata -> copia inmutable + libera pin productor.
    out = b.prune(now=1002.0)
    assert out == [("c-pin", "first_expired")]
    assert "c-pin" in released and buf.get(1).pinned is False
    # El fotograma original puede desaparecer del búfer sin perder la copia.
    for i in range(2, 12):
        buf.push(i, 1001.0 + i * 0.1, b"other" * 10000)
    buf.clear()
    assert buf.get(1) is None

    entry = b.take_deferred()
    assert entry is not None
    assert entry["payload"] == content
    assert entry["event_id"] == "ev-pin"
    assert entry["frame_ts"] == 1000.0
    assert b.complete_deferred(entry["candidate_id"],
                               result=AttemptResult.DETECTOR_OK_FACES)
    assert b.stats()["deferred_pending"] == 0
    assert b.stats()["deferred_inflight"] == 0
    # Una sola liberación del pin productor.
    assert released.count("c-pin") == 1


# ---------------------------------------------------------------------------
# Presupuesto real de memoria y rechazo
# ---------------------------------------------------------------------------


def test_presupuesto_usa_bytes_reales_no_64kb(tmp_path):
    clock = Clock()
    pres = PresupuestoGlobal(
        str(tmp_path / "pres.json"),
        limites={"buffer": 0, "decoded": 0, "candidates": 0,
                 "deferred": 1000},
        ttl_s=60)
    sizes = {"p1": 300, "p2": 800, "p3": 300}
    b = _base_broker(clock, deferred_bytes=64 * 1024,
                     presupuesto=pres, owner_id="broker:s04",
                     frame_reader=lambda c: b"Z" * sizes[c.candidate_id])
    c = _cand("p1", event="e1")
    assert b.submit(c) is SubmitResult.STALE
    st = b.stats()
    assert st["deferred_pending"] == 1
    assert st["deferred_bytes_queued"] == 300
    assert pres.snapshot()["usado"]["deferred"] == 300
    # Segundo 800 B no cabe en el presupuesto (300+800 > 1000): denegado.
    c2 = _cand("p2", event="e2")
    assert b.submit(c2) is SubmitResult.STALE
    st = b.stats()
    assert st["deferred_budget_denied"] == 1
    assert st["deferred_pending"] == 1
    assert pres.snapshot()["usado"]["deferred"] == 300
    # Al consumir/liberar la referencia se devuelve el presupuesto real.
    entry = b.take_deferred()
    assert entry["payload"] == b"Z" * 300
    assert pres.snapshot()["usado"]["deferred"] == 0
    assert b.complete_deferred(entry["candidate_id"],
                               result=AttemptResult.STALE)
    # Ahora sí cabe un nuevo diferido.
    assert b.submit(_cand("p3", event="e3")) is SubmitResult.STALE
    assert pres.snapshot()["usado"]["deferred"] == 300


def test_sin_fotograma_no_se_difiere_ni_se_inventa_evidencia():
    clock = Clock()
    b = _base_broker(clock, frame_reader=lambda c: None)
    assert b.submit(_cand("nf", event="e-nf")) is SubmitResult.STALE
    st = b.stats()
    assert st["deferred_pending"] == 0
    assert st["drop_reasons"].get("deferred_no_frame") == 1


# ---------------------------------------------------------------------------
# TTL, resolución previa y cierre/cambio de generación
# ---------------------------------------------------------------------------


def test_ttl_barrido_sin_candidatos_y_drenaje():
    clock = Clock()
    b = _base_broker(clock, deferred_max_age_s=10.0,
                     frame_reader=lambda c: b"t" * 10)
    assert b.submit(_cand("t1", event="e-t1")) is SubmitResult.STALE
    clock.advance(11.0)
    # Barrido TTL aunque no entren candidatos nuevos.
    dropped = b.sweep_deferred()
    assert dropped == 1
    st = b.stats()
    assert st["deferred_pending"] == 0
    assert st["deferred_expired"] == 1
    assert st["drop_reasons"].get("deferred_ttl") == 1
    assert b.take_deferred() is None


def test_take_deferred_descarta_ttl_y_resuelto_antes_de_empezar():
    clock = Clock()
    b = _base_broker(clock, deferred_max_age_s=10.0,
                     frame_reader=lambda c: b"v" * 10)
    assert b.submit(_cand("a", event="ev-a")) is SubmitResult.STALE
    clock.advance(5.0)
    assert b.submit(_cand("b", event="ev-b")) is SubmitResult.STALE
    clock.advance(6.0)  # a tiene 11s (TTL), b tiene 6s (válida)
    entry = b.take_deferred()
    assert entry is not None and entry["candidate_id"] == "b"
    assert b.stats()["deferred_expired"] == 1
    assert b.complete_deferred("b", result=AttemptResult.DETECTOR_OK_EMPTY)

    # Evento resuelto antes de empezar: se descarta sin consumir.
    clock.advance(1.0)
    assert b.submit(_cand("r", event="ev-r")) is SubmitResult.STALE
    # Otra vía del mismo evento produce inferencia real -> evento resuelto.
    imp = _cand("r2", event="ev-r", idx=1, ts=clock.t, priority=4)
    assert b.submit(imp) is SubmitResult.ACCEPTED
    got, _w = b.pop_with_meta()
    assert got is not None and got.candidate_id == "r2"
    b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    assert b.take_deferred() is None
    st = b.stats()
    assert st["deferred_discarded_resolved"] == 1
    assert st["deferred_pending"] == 0


def test_cierre_impide_transferencia_y_diario_de_interrumpidos(tmp_path):
    clock = Clock()
    b = _base_broker(clock, frame_reader=lambda c: b"d" * 20)
    assert b.submit(_cand("d1", event="ev-d1")) is SubmitResult.STALE
    assert b.submit(_cand("d2", event="ev-d2")) is SubmitResult.STALE
    journal = str(tmp_path / "deferred_interrupted.jsonl")
    res = b.drop_all_deferred(cause="cambio_generacion",
                              journal_path=journal, generation="g2")
    assert res["dropped"] == 2 and res["journal_rows"] == 2
    rows = [json.loads(x) for x in open(journal, encoding="utf-8")]
    assert len(rows) == 2
    assert all(r["state"] == "interrupted" for r in rows)
    assert all(r["generation"] == "g2" for r in rows)
    assert all("payload" not in r for r in rows)
    st = b.stats()
    assert st["deferred_pending"] == 0
    assert st["deferred_interrupted"] == 2
    # Cierre: no se aceptan nuevas transferencias.
    b.close()
    payloads = {"x": b"x" * 10}
    b2 = _base_broker(Clock(), frame_reader=lambda c: payloads.get("x"))
    b2.close()
    assert b2.submit(_cand("x", event="ev-x")) is SubmitResult.STALE
    assert b2.stats()["deferred_pending"] == 0
    assert b2.stats()["drop_reasons"].get("deferred_closed") == 1


# ---------------------------------------------------------------------------
# Carreras: transferencia/cierre y consumo único concurrente
# ---------------------------------------------------------------------------


def test_carrera_transferencia_y_cierre_sin_duplicados():
    clock = Clock()
    b = _base_broker(clock, deferred_max=512, max_frame_age_s=1.0,
                     frame_reader=lambda c: b"r" * 64)
    n = 200
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(5)

    def producer(start):
        barrier.wait()
        for i in range(start, start + n // 4):
            c = _cand(f"rc{i}", event=f"rev{i}")
            r = b.submit(c)
            with lock:
                results.append(c.candidate_id)
            assert r is SubmitResult.STALE

    def closer():
        barrier.wait()
        b.close()

    threads = [threading.Thread(target=producer, args=(k * (n // 4),))
               for k in range(4)]
    threads.append(threading.Thread(target=closer))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    st = b.stats()
    snap = b.deferred_snapshot()
    cids = [e["candidate_id"] for e in snap]
    assert len(cids) == len(set(cids))
    assert st["deferred_pending"] == len(cids)
    assert len(results) == n
    assert st["deferred_pending"] + st["deferred_rejected"] == n
    b.drop_all_deferred(cause="test")
    assert b.stats()["deferred_pending"] == 0


def test_consumo_concurrente_referencia_unica_y_complete_idempotente():
    clock = Clock()
    b = _base_broker(clock, deferred_max=200,
                     frame_reader=lambda c: b"c" * 32)
    for i in range(100):
        assert b.submit(_cand(f"cc{i}", event=f"ec{i}")) is SubmitResult.STALE

    claimed = []
    claim_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def consumer():
        barrier.wait()
        while True:
            entry = b.take_deferred()
            if entry is None:
                return
            with claim_lock:
                claimed.append(entry["candidate_id"])
            assert b.complete_deferred(
                entry["candidate_id"],
                result=AttemptResult.DETECTOR_OK_EMPTY)
            # Segundo cierre del mismo consumidor: idempotente.
            assert not b.complete_deferred(
                entry["candidate_id"],
                result=AttemptResult.DETECTOR_OK_EMPTY)

    ts = [threading.Thread(target=consumer) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert len(claimed) == 100 and len(set(claimed)) == 100
    st = b.stats()
    assert st["deferred_pending"] == 0 and st["deferred_inflight"] == 0
    assert st["deferred_consumed"] == 100
    assert st["deferred_completed_real"] == 100


# ---------------------------------------------------------------------------
# Integración: consumidor del worker + publicación idempotente original
# ---------------------------------------------------------------------------


class RecordingSink:
    def __init__(self):
        self.calls = []

    def apply(self, d):
        self.calls.append(d)
        return "applied"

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


def _face(emb):
    a = np.asarray(emb, dtype=np.float32)
    return SimpleNamespace(embedding=(a / np.linalg.norm(a)).tolist(),
                           bbox=(0, 0, 400, 400), det_score=0.9, kps=None)


def test_worker_procesa_diferido_sin_tocar_last_done_ni_release_vivo(tmp_path):
    clock = Clock()
    pres = PresupuestoGlobal(
        str(tmp_path / "pres.json"),
        limites={"buffer": 0, "decoded": 0, "candidates": 0,
                 "deferred": 10000}, ttl_s=60)
    payload = b"ORIGINAL-JPEG-DEFERRED"
    b = _base_broker(clock, presupuesto=pres, owner_id="broker:s04w",
                     frame_reader=lambda c: payload)
    c = _cand("w1", event="evt", cam="21", idx=7, ts=990.0)
    assert b.submit(c) is SubmitResult.STALE
    assert pres.snapshot()["usado"]["deferred"] == len(payload)

    spool = EvidenceSpool(tmp_path)
    released = []

    def release(cand):
        released.append(cand.candidate_id)
        # Si el worker intentara soltar el pin de un frame del búfer vivo,
        # esto fallaría al no haber búfer; basta con registrar la llamada.
        raise AssertionError("release vivo llamado para diferido")

    sup = StreamSupervisor(spool=spool, broker=b, generation="g1",
                           release=lambda cand: released.append(
                               cand.candidate_id))
    cfg = Config()
    cfg.stream_publish_sin_rostro = False
    cfg.identity_min_sharpness = 0.0
    cfg.identity_min_face_side = 10.0
    cfg.identity_min_det_score = 0.5
    cfg.identity_session_min_obs = 1
    sink = RecordingSink()
    store = FakeStore()
    identity = AutonomousIdentityService(store, cfg)
    w = InferenceWorker(
        broker=b, supervisor=sup,
        buffer_for=lambda cand: (_ for _ in ()).throw(
            AssertionError("no debe leer el búfer del diferido")),
        release=release, store=store, cfg=cfg, sink=sink,
        identity=identity, generation="g1", local_id=1,
        review_root=str(tmp_path),
        analyze_fn=lambda img: [_face([1, 0, 0, 0])],
        decode_fn=lambda j: "img", crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes", clock=clock,
    )
    assert w.process_deferred_once() == 1
    assert len(sink.calls) == 1
    # Publicación sobre la evidencia original (misma clave rep_key).
    assert sink.calls[0]["key"] == "evt:7:0"
    assert sink.calls[0]["ts"] == 990.0
    assert w.deferred_processed == 1
    assert w._last_done == {}          # no actualiza last_done en vivo
    assert released == []              # no libera pin del búfer vivo
    st = b.stats()
    assert st["deferred_pending"] == 0 and st["deferred_inflight"] == 0
    assert st["deferred_completed_real"] == 1
    assert pres.snapshot()["usado"]["deferred"] == 0
    # No hay una segunda referencia: no se publica ni se libera dos veces.
    assert w.process_deferred_once() == 0
    assert len(sink.calls) == 1
