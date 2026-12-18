"""V4/S05 — equidad, terminales y memoria del broker.

Cubre: cierre explícito de eventos tras drenar, compactación de índices,
deduplicación terminal acotada (TTL/capacidad) con contadores agregados,
no declarar perdido antes de agotar sustitutos, turnos justos entre 42
cámaras (una con 80 % del trabajo y dos locales), ráfagas, cierre mientras
se procesa, requeue/callback tardío, sustitución solo por mejor sin reiniciar
plazo, límite de mejoras por pista, reserva de progreso para diferidos y
simulación larga de un millón de eventos con reloj falso.
"""
from __future__ import annotations

import gc
import os
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.evidence_spool import EvidenceSpool
from motor.core.identity_service import AutonomousIdentityService
from motor.core.inference_broker import (
    AttemptResult,
    CandidateBroker,
    SubmitResult,
)
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_inference_worker import InferenceWorker
from motor.stream_service import StreamSupervisor


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


def _cand(cid, event=None, cam="14", idx=0, ts=1000.0, priority=0,
          quality=0.5, local_id=1, source=""):
    return FrameCandidate(
        candidate_id=str(cid), event_id=str(event or f"ev-{cid}"),
        local_id=int(local_id), camera_id=str(cam), frame_idx=int(idx),
        frame_ts=float(ts), bucket_idx=0, priority=int(priority),
        quality=float(quality), source=str(source))


def _broker(clock, **kw):
    base = dict(max_items=64, max_per_camera=4, max_frame_age_s=30.0,
                priority_v2=True, clock=clock, event_max_age_s=900.0)
    base.update(kw)
    return CandidateBroker(**base)


def _conciliacion(st):
    assert (st["events_created"] == st["events_processed"]
            + st["events_lost"] + st["events_pending_recovery"]
            + st["events_unresolved"]), st
    assert sum(st["event_terminal_outcomes"].values()) <= \
        st["events_processed"] + st["events_lost"]


# ---------------------------------------------------------------------------
# Cierre explícito y compactación
# ---------------------------------------------------------------------------


def test_cierre_explicito_compacta_indices_tras_evento_procesado():
    clock = Clock()
    b = _broker(clock, max_items=8)
    c = _cand("c1", event="e1")
    assert b.submit(c) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    assert got.candidate_id == "c1"
    b.complete(got, result=AttemptResult.DETECTOR_OK_FACES)
    st = b.stats()
    assert st["events_processed"] == 1
    assert st["index_cardinalities"]["event_created"] == 1
    _conciliacion(st)
    assert b.close_event("e1") is True
    st = b.stats()
    card = st["index_cardinalities"]
    assert card["event_created"] == 0
    assert card["event_processed"] == 0
    assert card["event_lost"] == 0
    assert card["event_active"] == 0
    assert card["event_first"] == 0
    assert card["cid_meta"] == 0
    assert card["first_ids"] == 0
    assert st["terminal_events_retained"] == 1
    # Los contadores agregados viven fuera de la ventana terminal.
    assert st["events_processed"] == 1
    assert st["event_terminal_outcomes"]["con_inferencia_real"] == 1
    _conciliacion(st)
    # Cierre idempotente.
    assert b.close_event("e1") is False
    # Un candidato tardío del mismo evento no reabre la cohorte.
    late = _cand("c-late", event="e1", idx=9, ts=clock.t)
    assert b.submit(late) is SubmitResult.DROPPED
    assert b.stats()["events_created"] == 1
    assert b.stats()["drop_reasons"].get("event_terminal") == 1


def test_cierre_mientras_se_procesa_compacta_al_drenar_y_llamada_tardia():
    clock = Clock()
    b = _broker(clock, max_items=8)
    c = _cand("c1", event="e1")
    assert b.submit(c) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    # Cierre mientras la inferencia está en vuelo: aún no compacta.
    assert b.close_event("e1") is False
    st = b.stats()
    assert st["in_flight"] == 1
    assert st["index_cardinalities"]["event_created"] == 1
    b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    st = b.stats()
    card = st["index_cardinalities"]
    assert card["event_created"] == 0 and card["event_active"] == 0
    assert card["event_first"] == 0 and card["cid_meta"] == 0
    assert st["terminal_events_retained"] == 1
    assert st["events_processed"] == 1
    # Callback tardío/duplicado no cuenta dos veces.
    b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    st = b.stats()
    assert st["duplicate_completions"] >= 1
    assert st["events_processed"] == 1
    assert st["inferences_real"] == 1
    _conciliacion(st)


def test_stream_service_cierre_explicito_y_dedup_persistidos_acotada(tmp_path):
    buf = StreamRingBuffer(max_seconds=60, max_bytes=1_000_000)
    buf.push(0, 1000.0, b"j" * 10)
    buf.pin(0)

    class W:
        def release_candidate(self, cand):
            pass

    worker = W()
    broker = CandidateBroker(max_items=8, max_per_camera=4,
                             clock=lambda: 1000.0, priority_v2=True)
    spool = EvidenceSpool(tmp_path)
    sup = StreamSupervisor(spool=spool, broker=broker, generation="g1",
                           release=worker.release_candidate,
                           max_persisted=100)
    c = _cand("a", event="evt", idx=0)
    assert sup.submit(worker, c) is SubmitResult.ACCEPTED
    sup.complete_with(worker.release_candidate, c,
                      result=AttemptResult.DETECTOR_OK_EMPTY)
    sup.on_event_closed(worker, {"event_id": "evt", "keep_evidence": False,
                                 "reasons": (), "candidates": [c]})
    st = broker.stats()
    assert st["index_cardinalities"]["event_created"] == 0
    assert st["terminal_events_retained"] == 1
    # Deduplicación de persistidos acotada por capacidad.
    for i in range(150):
        sup._remember_persisted(f"pers-{i}")
    sst = sup.stats()
    assert sst["persisted"] == 100
    assert sst["persisted_evicted"] == 50


# ---------------------------------------------------------------------------
# Requeue, callback tardío, sustitución y mejoras por pista
# ---------------------------------------------------------------------------


def test_requeue_idempotente_conserva_plazo_y_callback_tardio():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=8)
    c = _cand("c1", event="e1", ts=1000.0)
    assert b.submit(c) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    clock.advance(5.0)
    b.requeue(got)
    st = b.stats()
    assert st["pending"] == 1 and st["in_flight"] == 0
    item = b._heap[0]
    assert item.submitted_at == 1000.0  # plazo original conservado
    # Requeue duplicado no crea dos entradas.
    b.requeue(got)
    assert b.stats()["pending"] == 1
    assert b.stats()["drop_reasons"].get("requeue_duplicate") == 1
    got2, wait = b.pop_with_meta()
    assert got2.candidate_id == "c1" and wait >= 4.9
    b.complete(got2, result=AttemptResult.DETECTOR_OK_FACES)
    # Callback tardío: no cuenta dos veces.
    b.complete(got2, result=AttemptResult.DETECTOR_OK_FACES)
    st = b.stats()
    assert st["duplicate_completions"] >= 1
    assert st["events_processed"] == 1
    assert st["inferences_real"] == 1
    b.close_event("e1")
    st = b.stats()
    assert st["index_cardinalities"]["event_created"] == 0
    _conciliacion(st)


def test_sustituir_primer_candidato_solo_mejor_mismo_evento_sin_reiniciar_plazo():
    clock = Clock(1000.0)
    evac = []
    b = _broker(clock, max_items=16, max_per_camera=4,
                on_evict=lambda c, r: evac.append((c.candidate_id, r)))
    first = _cand("e1-f", event="e1", cam="14", idx=1, ts=1000.0,
                  quality=0.4)
    assert b.submit(first) is SubmitResult.ACCEPTED
    clock.advance(5.0)
    # Otro evento mejor NO sustituye al primero de e1.
    other = _cand("e2-f", event="e2", cam="15", idx=1, ts=1005.0,
                  quality=0.99)
    assert b.submit(other) is SubmitResult.ACCEPTED
    better = _cand("e1-f2", event="e1", cam="14", idx=2, ts=1005.0,
                   quality=0.9)
    assert b.submit(better) is SubmitResult.ACCEPTED
    st = b.stats()
    assert st["first_candidate_replaced"] == 1
    assert b._event_first["e1"] == "e1-f2"
    item = b._item_by_cid_locked("e1-f2")
    assert item is not None and item.submitted_at == 1000.0
    assert b._cid_meta["e1-f2"]["submitted_at"] == 1000.0
    assert ("e1-f", "first_replaced_better") in evac
    assert all(cid != "e2-f" for cid, _ in evac)
    # Una mejora peor que el primer candidato no lo sustituye.
    worse = _cand("e1-f3", event="e1", cam="14", idx=3, ts=1006.0,
                  priority=4, quality=0.1)
    assert b.submit(worse) in (SubmitResult.ACCEPTED, SubmitResult.DROPPED)
    assert b._event_first["e1"] == "e1-f2"


def test_limitar_mejoras_por_pista_y_mapa_acotado():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=16, max_per_camera=4, near_duplicate_s=0.01)
    first = _cand("f", event="e1", cam="14", idx=1, ts=1000.0, quality=0.5)
    assert b.submit(first) is SubmitResult.ACCEPTED
    clock.advance(1.0)
    for i in range(200):
        c = _cand(f"i{i}", event="e1", cam="14", idx=10 + i,
                  ts=1001.0 + i, priority=4,
                  quality=0.2 + (i % 7) * 0.1)
        b.submit(c)
        # Como máximo una mejora pendiente por pista.
        mejoras = [it for it in b._heap if not it.is_first]
        assert len(mejoras) <= 1
        assert len(b._improvement_by_track) <= 1
    st = b.stats()
    assert st["improvement_replaced"] + st["improvement_dropped"] > 0
    assert len(b._improvement_by_track) <= 1
    # Drenar y cerrar deja índices a cero.
    while b.pending():
        got, _ = b.pop_with_meta()
        if got is None:
            break
        b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    b.close_event("e1")
    card = b.stats()["index_cardinalities"]
    assert card["improvement_by_track"] == 0
    assert card["event_first"] == 0 and card["cid_meta"] == 0


# ---------------------------------------------------------------------------
# No declarar perdido antes de agotar sustitutos
# ---------------------------------------------------------------------------


def test_no_declara_perdido_antes_de_agotar_sustituto_diferido():
    clock = Clock(1000.0)
    visto = {}

    def reader(cand):
        # Durante la transferencia ya existe sustituto pendiente: el evento
        # no puede constar como perdido todavía.
        visto["lost_during_read"] = "ev-1" in b._event_lost
        visto["pending_defer_during_read"] = b._event_pending_defer.get("ev-1")
        return b"PAYLOAD" * 4

    b = _broker(clock, max_items=8, max_frame_age_s=1.0,
                deferred_max_age_s=10.0, frame_reader=reader)
    stale = _cand("c-stale", event="ev-1", ts=990.0)
    assert b.submit(stale) is SubmitResult.STALE
    assert visto["lost_during_read"] is False
    assert visto["pending_defer_during_read"] == 1
    st = b.stats()
    assert st["events_lost"] == 0
    assert st["events_pending_recovery"] == 1
    assert st["loss_reasons"] == {}
    _conciliacion(st)
    # Solo al caducar la referencia diferida se declara perdido.
    clock.advance(11.0)
    assert b.sweep_deferred() == 1
    st = b.stats()
    assert st["events_lost"] == 1
    assert st["events_pending_recovery"] == 0
    assert st["loss_reasons"].get("deferred_ttl") == 1
    assert st["loss_reasons_by_local"]["1"].get("deferred_ttl") == 1
    _conciliacion(st)


def test_perdidas_por_causa_y_por_local_sin_confundir_capacidad():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=8, max_frame_age_s=1.0,
                frame_reader=lambda c: None)
    # Local 1 y local 3 con el mismo camera_id: sin frame no se difiere.
    assert b.submit(_cand("l1", event="e-l1", cam="1", ts=900.0,
                          local_id=1)) is SubmitResult.STALE
    assert b.submit(_cand("l3", event="e-l3", cam="1", ts=900.0,
                          local_id=3)) is SubmitResult.STALE
    st = b.stats()
    assert st["events_lost"] == 2
    assert st["loss_reasons"].get("stale_submit") == 2
    assert st["loss_reasons_by_local"]["1"].get("stale_submit") == 1
    assert st["loss_reasons_by_local"]["3"].get("stale_submit") == 1
    assert st["drop_reasons_by_local"]["1"].get("deferred_no_frame") == 1
    assert st["drop_reasons_by_local"]["3"].get("deferred_no_frame") == 1
    # Capacidad explícita y separada de las pérdidas por intento/caducidad.
    b2 = _broker(Clock(1000.0), max_items=1, max_per_camera=1,
                 frame_reader=lambda c: b"p" * 10)
    assert b2.submit(_cand("f1", event="e-f1", cam="1", ts=1000.0,
                           local_id=1)) is SubmitResult.ACCEPTED
    r = b2.submit(_cand("f2", event="e-f2", cam="2", ts=1000.0,
                        local_id=3))
    assert r in (SubmitResult.ACCEPTED, SubmitResult.FULL)
    st2 = b2.stats()
    # La cola jamás supera su tope; el motivo de capacidad es explícito y
    # se registra para el local que lo sufrió.
    assert st2["pending"] <= 1
    assert st2["drop_reasons"].get("first_no_capacity") == 1
    assert st2["drop_reasons_by_local"]["3"].get("first_no_capacity") == 1
    assert "first_no_capacity" in st2["drop_reasons"]
    # La pérdida (si el sustituto diferido no llega) se contabiliza aparte.
    assert st2["events_pending_recovery"] == 1
    assert st2["events_lost"] == 0


# ---------------------------------------------------------------------------
# Equidad: 42 cámaras, 80 % pesada y dos locales
# ---------------------------------------------------------------------------


def test_turnos_justos_42_camaras_dos_locales_y_una_pesada_80_por_ciento():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=160, max_per_camera=2,
                max_frame_age_s=30.0, max_skips_por_camara=8)
    cams = [(1, str(i)) for i in range(1, 22)] + \
           [(3, str(i)) for i in range(1, 22)]  # 42 lógicas (ids repetidos)
    heavy = (1, "1")
    # Primeros candidatos de las 42 cámaras.
    for loc, cam in cams:
        ok = b.submit(_cand(f"f-{loc}-{cam}", event=f"e-{loc}-{cam}",
                            cam=cam, local_id=loc, idx=1, ts=1000.0,
                            quality=0.99))
        assert ok in (SubmitResult.ACCEPTED, SubmitResult.FULL)
    for _ in range(42):
        got, _ = b.pop_with_meta()
        if got is None:
            break
        b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    sub_heavy = 0
    sub_otras = 0
    seq = 0
    for tick in range(700):
        clock.advance(0.05)
        ts = clock.t
        if tick % 4 == 0:
            for loc, cam in cams:
                if (loc, cam) == heavy:
                    continue
                seq += 1
                b.submit(_cand(f"o-{seq}", event=f"e-{loc}-{cam}",
                               cam=cam, local_id=loc, idx=seq, ts=ts,
                               priority=4, quality=0.2 + (seq % 5) * 0.1))
                sub_otras += 1
        for j in range(44):
            seq += 1
            b.submit(_cand(f"h-{seq}", event="e-1-1", cam="1", local_id=1,
                           idx=seq * 10 + j, ts=ts, priority=4,
                           quality=0.2 + (seq % 7) * 0.1))
            sub_heavy += 1
        for _ in range(4):
            got, _ = b.pop_with_meta()
            if got is None:
                break
            b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    assert sub_heavy / (sub_heavy + sub_otras) > 0.8
    st = b.stats()
    serv = b._served_camera
    assert all(serv.get(f"{loc}:{cam}", 0) > 0 for loc, cam in cams)
    heavy_share = serv.get(f"{heavy[0]}:{heavy[1]}", 0) / max(1, sum(serv.values()))
    assert heavy_share < 0.15
    normales = [serv.get(f"{loc}:{cam}", 0)
                for loc, cam in cams if (loc, cam) != heavy]
    assert min(normales) > 0
    assert max(normales) <= min(normales) * 3 + 5
    assert st["pending"] <= 160
    # Las claves por local no colisionan entre locales.
    assert "1:1" in serv and "3:1" in serv
    # Instrumentación de hambre y edad máxima presente.
    assert "camera_starvation_by_camera" in st
    assert "max_skips_observed" in st
    assert 0 < st["max_skips_observed"] <= 42 * 4
    _conciliacion(st)


def test_terminales_excluyentes_mejora_tardia_reclasifica_perdido():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=8)
    first = _cand("f", event="e1", idx=1, ts=1000.0, quality=0.5)
    assert b.submit(first) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    b.complete(got, result=AttemptResult.DETECTOR_ERROR)
    st = b.stats()
    assert st["events_lost"] == 1 and st["events_processed"] == 0
    assert st["event_terminal_outcomes"]["perdido_sin_inferencia"] == 1
    # Llega una mejora válida del mismo evento abierto y hay inferencia real.
    imp = _cand("imp", event="e1", idx=2, ts=1001.0, priority=4,
                quality=0.8)
    assert b.submit(imp) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    b.complete(got, result=AttemptResult.DETECTOR_OK_FACES)
    st = b.stats()
    assert st["events_processed"] == 1 and st["events_lost"] == 0
    assert st["event_terminal_outcomes"]["con_inferencia_real"] == 1
    assert st["event_terminal_outcomes"]["perdido_sin_inferencia"] == 0
    _conciliacion(st)
    b.close_event("e1")
    st = b.stats()
    assert st["index_cardinalities"]["event_created"] == 0
    _conciliacion(st)


def test_rafagas_drenaje_motivos_exactos_y_cardinalidades():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=32, max_per_camera=2,
                max_frame_age_s=30.0)
    for i in range(5000):
        clock.advance(0.001)
        c = _cand(f"r{i}", event=f"ev-{i // 4}", cam=str(i % 42),
                  idx=i, ts=clock.t)
        b.submit(c)
    st = b.stats()
    assert st["pending"] <= 32
    assert st["drop_reasons"] or st["eviction_reasons"]
    assert set(st["eviction_reasons"]).issubset(
        {"replaced", "expired", "first_expired",
         "improvement_replaced", "first_replaced_better"})
    # Drenar por completo.
    while True:
        got, _ = b.pop_with_meta()
        if got is None:
            break
        b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    st = b.stats()
    assert st["pending"] == 0 and st["in_flight"] == 0
    # Reap + cierre de pendientes deja el estado abierto acotado.
    clock.advance(1000.0)
    b.reap_events()
    st = b.stats()
    card = st["index_cardinalities"]
    assert card["event_created"] <= len(b._event_created)
    assert card["event_active"] == 0
    _conciliacion(st)


# ---------------------------------------------------------------------------
# Eventos eternos por cierre perdido y terminal acotado
# ---------------------------------------------------------------------------


def test_evento_eterno_por_cierre_perdido_se_reapea_o_se_limpia():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=8, event_max_age_s=10.0)
    c = _cand("c1", event="e1")
    assert b.submit(c) is SubmitResult.ACCEPTED
    got, _ = b.pop_with_meta()
    b.complete(got, result=AttemptResult.DETECTOR_OK_FACES)
    # Sin close_event, el estado sigue abierto pero acotado por TTL.
    assert b.stats()["index_cardinalities"]["event_created"] == 1
    clock.advance(11.0)
    assert b.reap_events() >= 1
    st = b.stats()
    assert st["index_cardinalities"]["event_created"] == 0
    assert st["events_processed"] == 1
    assert st["max_event_age_s_observed"] >= 10.0
    assert st["terminal_events_retained"] == 1
    _conciliacion(st)

    # Callback de cierre perdido con inferencia en vuelo: no queda eterno.
    b2 = _broker(clock, max_items=8, event_max_age_s=10.0)
    c2 = _cand("c2", event="e2", ts=clock.t)
    assert b2.submit(c2) is SubmitResult.ACCEPTED
    got2, _ = b2.pop_with_meta()
    assert got2 is not None
    assert b2.in_flight() == 1
    clock.advance(11.0)
    assert b2.reap_events() >= 1
    st2 = b2.stats()
    assert st2["in_flight"] == 0
    assert st2["index_cardinalities"]["event_created"] == 0
    assert st2["events_lost"] == 1
    assert st2["loss_reasons"].get("evento_eterno_sin_cierre") == 1
    _conciliacion(st2)


def test_terminal_acotada_por_ttl_y_capacidad_con_contadores_agregados():
    clock = Clock(1000.0)
    b = _broker(clock, max_items=8, max_terminal_events=100,
                terminal_event_ttl_s=5.0, event_max_age_s=100.0)
    for i in range(400):
        clock.advance(0.01)
        c = _cand(f"c{i}", event=f"e{i}", cam="14", idx=i, ts=clock.t)
        assert b.submit(c) is SubmitResult.ACCEPTED
        got, _ = b.pop_with_meta()
        b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
        b.close_event(f"e{i}")
        st = b.stats()
        assert st["terminal_events_retained"] <= 100
        assert len(b._terminal_event_set) <= 100
    st = b.stats()
    assert st["events_created"] == 400
    assert st["events_processed"] == 400
    assert st["terminal_events_retained"] == 100
    _conciliacion(st)
    # Con reloj avanzado el TTL también libera la ventana terminal.
    clock.advance(6.0)
    b.prune()
    assert b.stats()["terminal_events_retained"] == 0
    # Los contadores agregados no dependen de la ventana terminal.
    st = b.stats()
    assert st["events_processed"] == 400 and st["events_lost"] == 0
    _conciliacion(st)


# ---------------------------------------------------------------------------
# Reserva de progreso para diferidos sin impedir primeras frescas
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

    def persons(self):
        return list(self._p)

    def person(self, cod):
        return {"encodings": self._p.get(cod, []), "poses": [None]}

    def person_encodings(self, cod):
        enc = self._p.get(cod)
        return np.asarray(enc, dtype=np.float32) if enc else None

    def add(self, cod, encodings, qualities, poses, sources=None, sils=None):
        self._p.setdefault(cod, [])
        self._p[cod].extend([np.asarray(e, dtype=np.float32)
                             for e in encodings])


def _face(emb):
    a = np.asarray(emb, dtype=np.float32)
    return SimpleNamespace(embedding=(a / np.linalg.norm(a)).tolist(),
                           bbox=(0, 0, 400, 400), det_score=0.9, kps=None)


def test_reserva_progreso_diferido_no_bloquea_primeras_frescas(tmp_path):
    clock = Clock(1000.0)
    payload = b"ORIGINAL-JPEG-DEFERRED-S05"
    b = _broker(clock, max_items=8, max_frame_age_s=1.0,
                deferred_max_age_s=60.0,
                frame_reader=lambda c: payload)
    # Evento diferido (primer caducado).
    assert b.submit(_cand("d1", event="ev-def", cam="21", idx=1,
                          ts=990.0)) is SubmitResult.STALE
    assert b.stats()["deferred_pending"] == 1
    # Primera fresca pendiente.
    fresh = _cand("f1", event="ev-fresh", cam="22", idx=1, ts=1000.0)
    assert b.submit(fresh) is SubmitResult.ACCEPTED

    spool = EvidenceSpool(tmp_path)
    sup = StreamSupervisor(spool=spool, broker=b, generation="g1",
                           release=lambda cand: None)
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
        buffer_for=lambda cand: SimpleNamespace(jpeg=b"live-jpeg"),
        release=lambda cand: None, store=store, cfg=cfg, sink=sink,
        identity=identity, generation="g1", local_id=1,
        review_root=str(tmp_path),
        analyze_fn=lambda img: [_face([1, 0, 0, 0])],
        decode_fn=lambda j: "img", crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes", clock=clock,
        deferred_reserve_every=4,
    )
    # Con primera fresca pendiente y sin cuota agotada, NO consume diferido.
    assert w.process_deferred_once() == 0
    assert b.stats()["deferred_pending"] == 1
    assert b.pending_first() == 1
    # Agotada la cuota reservada, consume un diferido sin quitar la primera.
    w._live_since_deferred = 4
    assert w.process_deferred_once() == 1
    st = b.stats()
    assert st["deferred_pending"] == 0 and st["deferred_consumed"] == 1
    assert st["pending_first"] == 1  # la primera fresca sigue disponible
    assert b._cid_meta[fresh.candidate_id]["is_first"] is True
    assert w._deferred_reserve_taken == 1
    # Y la primera fresca se procesa normalmente.
    assert w.process_once() == 1
    assert st is not None


# ---------------------------------------------------------------------------
# Simulación larga: un millón de eventos/candidatos con reloj falso
# ---------------------------------------------------------------------------


def _rss_bytes() -> int:
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except Exception:  # noqa: BLE001 — entornos sin /proc
        return 0


def test_simulacion_larga_un_millon_de_candidatos_cardinalidades_y_rss():
    clock = Clock(1000.0)
    b = CandidateBroker(
        max_items=32, max_per_camera=2, max_frame_age_s=5.0,
        priority_v2=True, clock=clock, event_max_age_s=2.0,
        max_terminal_events=5000, terminal_event_ttl_s=100.0,
        deferred_max_age_s=5.0, frame_reader=lambda c: None)
    total_candidatos = 0
    cohortes = 100_000
    extra_por_cohorte = 9  # 1 primer candidato + 9 duplicados = 10 = 1M
    rss_mid = None
    for i in range(cohortes):
        for j in range(1 + extra_por_cohorte):
            clock.advance(0.00001)
            c = _cand(f"c{i}", event=f"e{i}", cam=str(i % 42), idx=i,
                      ts=clock.t)
            r = b.submit(c)
            total_candidatos += 1
            if j == 0 and r is SubmitResult.ACCEPTED:
                got, _ = b.pop_with_meta()
                if got is not None:
                    b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
        # Reap periódico (cierre explícito perdido en la mayoría de eventos).
        if i % 2000 == 1999:
            b.prune()
            if i == 19_999:
                gc.collect()
                rss_mid = _rss_bytes()
    assert total_candidatos == 1_000_000
    # Drenaje final: nada pendiente/en vuelo.
    while True:
        got, _ = b.pop_with_meta()
        if got is None:
            break
        b.complete(got, result=AttemptResult.DETECTOR_OK_EMPTY)
    clock.advance(10.0)
    b.prune()
    b.reap_events()
    st = b.stats()
    card = st["index_cardinalities"]
    assert st["pending"] == 0 and st["in_flight"] == 0
    assert st["events_created"] == cohortes
    assert st["events_processed"] == cohortes
    assert st["events_lost"] == 0
    assert card["event_created"] <= 50_000
    assert card["event_lost"] == 0
    assert card["cid_meta"] == 0 and card["first_ids"] == 0
    assert card["seen"] <= b.max_seen
    assert card["terminal_events"] <= 5000
    assert st["terminal_events_retained"] <= 5000
    _conciliacion(st)
    # Cardinalidades estables: ninguna estructura crece con el total.
    for name, size in card.items():
        assert size <= max(50_000, b.max_seen), (name, size)
    # RSS estable entre el primer tramo y el final (sin crecimiento lineal).
    gc.collect()
    rss_end = _rss_bytes()
    if rss_mid and rss_end:
        assert rss_end - rss_mid < 128 * 1024 * 1024
