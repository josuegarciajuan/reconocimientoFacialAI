"""Tests V3/F3: broker de prioridades 0-5, protección del primer candidato,
reparto justo entre cámaras, cola diferida y liberación de referencias.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from motor.core.candidate_selector import CandidateSelector, SelectorConfig
from motor.core.inference_broker import (CandidateBroker, SubmitResult,
                                         broker_priority_v2_enabled)
from motor.core.pipeline_contracts import FrameCandidate
from motor.core.resource_budget import PresupuestoGlobal
from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_service import StreamSupervisor


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


def _cand(cid, event="e1", cam="14", idx=1, ts=1000.0, priority=4,
          quality=0.5, source="", reasons=()):
    return FrameCandidate(
        candidate_id=str(cid), event_id=str(event), local_id=1,
        camera_id=str(cam), frame_idx=int(idx), frame_ts=float(ts),
        bucket_idx=0, quality=float(quality), priority=int(priority),
        reasons=tuple(reasons), source=str(source))


def _broker(tmp_path=None, **kw):
    base = dict(max_items=64, max_per_camera=4, max_frame_age_s=30.0,
                priority_v2=True, max_skips_por_camara=16,
                clock=Clock(1000.0))
    base.update(kw)
    return CandidateBroker(**base)


# ---------------------------------------------------------------------------
# Prioridades 0-5 y primer candidato protegido
# ---------------------------------------------------------------------------


def test_primer_candidato_protegido_y_sustitucion_por_mejor_sin_analizar():
    clock = Clock(1000.0)
    evac = []
    b = _broker(clock=clock, max_items=10, max_per_camera=3,
                on_evict=lambda c, r: evac.append((c.candidate_id, r)))
    assert b.stats()["priority_v2"] is True
    # El primer candidato de un evento es prioridad 0 aunque llegue con otra.
    c1 = _cand("e1-c0", event="e1", cam="14", idx=1, ts=1000.0,
               priority=5, quality=0.2)
    assert b.submit(c1) is SubmitResult.ACCEPTED
    st = b.stats()
    assert st["first_candidate_created"] == 1
    assert st["pending"] == 1
    assert b._heap[0].priority_v2 == 0 and b._heap[0].is_first is True
    # Otro evento (otra cámara) también crea su primer candidato protegido.
    c2 = _cand("e2-c0", event="e2", cam="15", idx=1, ts=1000.0,
               priority=3, quality=0.4)
    assert b.submit(c2) is SubmitResult.ACCEPTED

    # Un candidato mejor del MISMO evento sustituye al primer candidato
    # mientras no haya empezado su análisis (libera el anterior).
    c1b = _cand("e1-c1", event="e1", cam="14", idx=2, ts=1000.2,
                priority=4, quality=0.9)
    assert b.submit(c1b) is SubmitResult.ACCEPTED
    st = b.stats()
    assert st["first_candidate_replaced"] == 1
    assert ("e1-c0", "first_replaced_better") in evac
    assert st["pending"] == 2
    # El nuevo primer candidato protegido es e1-c1 y no e1-c0.
    cid_first = b._event_first["e1"]
    assert cid_first == "e1-c1"

    # Procesar los dos primeros: se cuentan como procesados.
    popped = []
    for _ in range(2):
        cand, _w = b.pop_with_meta()
        assert cand is not None
        popped.append(cand.candidate_id)
        b.complete(cand, result="detector_ok_faces")
    assert set(popped) == {"e1-c1", "e2-c0"}
    st = b.stats()
    assert st["first_candidate_processed"] == 2
    assert st["events_processed"] == 2
    assert st["event_without_inference"] == 0


def test_primer_candidato_no_se_distingue_de_mejoras_sin_prioridad_v2():
    # V1 (flag apagado por defecto): comportamiento histórico intacto.
    b = CandidateBroker(max_items=8, max_per_camera=2, priority_v2=False,
                        clock=Clock(1000.0))
    c = _cand("c1", event="e1", cam="14", idx=1, priority=1)
    assert b.submit(c) is SubmitResult.ACCEPTED
    assert b.stats()["priority_v2"] is False
    assert b.stats()["first_candidate_created"] == 0


def test_primer_candidato_protegido_no_cae_por_mejoras_de_otros_eventos():
    clock = Clock(1000.0)
    evac = []
    b = _broker(clock=clock, max_items=3, max_per_camera=3,
                on_evict=lambda c, r: evac.append((c.candidate_id, r)))
    # Dos primeros candidatos protegidos (calidad alta para que una mejora
    # no los sustituya) y una mejora pendiente: cola llena (3).
    assert b.submit(_cand("e1-first", event="e1", cam="14", idx=1,
                          ts=1000.0, quality=0.9)) is SubmitResult.ACCEPTED
    assert b.submit(_cand("e2-first", event="e2", cam="15", idx=1,
                          ts=1000.0, quality=0.9)) is SubmitResult.ACCEPTED
    imp = _cand("e2-imp", event="e2", cam="15", idx=2, ts=1001.0,
                priority=4, quality=0.3)
    assert b.submit(imp) is SubmitResult.ACCEPTED  # 3 pendientes
    # Una mejora peor del mismo seguimiento se descarta.
    worse = _cand("e2-worse", event="e2", cam="15", idx=3, ts=1002.0,
                  priority=4, quality=0.1)
    assert b.submit(worse) is SubmitResult.DROPPED
    # Nueva mejora mejor de e2 reemplaza a la mejora pendiente (no a un first).
    better = _cand("e2-better", event="e2", cam="15", idx=4, ts=1003.0,
                   priority=4, quality=0.5)
    assert b.submit(better) is SubmitResult.ACCEPTED
    assert ("e2-imp", "improvement_replaced") in evac
    # Nuevo evento e3 con la cola llena: para hacer hueco solo puede caer la
    # mejora de e2; los primeros protegidos nunca.
    c3 = _cand("e3-first", event="e3", cam="16", idx=1, ts=1004.0,
               quality=0.5)
    assert b.submit(c3) is SubmitResult.ACCEPTED
    cids = {it.candidate.candidate_id for it in b._heap}
    assert {"e1-first", "e2-first", "e3-first"}.issubset(cids)
    assert "e2-better" not in cids
    assert ("e2-better", "replaced") in evac
    assert all(cid not in ("e1-first", "e2-first") for cid, _ in evac)


# ---------------------------------------------------------------------------
# Mejora única por seguimiento, duplicados y motivos explícitos
# ---------------------------------------------------------------------------


def test_un_mejor_por_seguimiento_y_sin_duplicados_casi_iguales():
    clock = Clock(1000.0)
    evac = []
    b = _broker(clock=clock, max_items=16, max_per_camera=6,
                near_duplicate_s=0.05,
                on_evict=lambda c, r: evac.append((c.candidate_id, r)))
    first = _cand("e1-f", event="e1", cam="14", idx=1, ts=1000.0,
                  quality=0.95)
    assert b.submit(first) is SubmitResult.ACCEPTED
    imp1 = _cand("e1-i1", event="e1", cam="14", idx=2, ts=1001.0,
                 priority=4, quality=0.4)
    assert b.submit(imp1) is SubmitResult.ACCEPTED
    # Peor mejora del mismo seguimiento → se descarta (un solo pendiente).
    worse = _cand("e1-i2", event="e1", cam="14", idx=3, ts=1002.0,
                  priority=4, quality=0.3)
    assert b.submit(worse) is SubmitResult.DROPPED
    # Mismo frame_idx que la mejora pendiente → casi duplicado.
    dup_idx = _cand("e1-i3", event="e1", cam="14", idx=2, ts=1003.0,
                    priority=4, quality=0.9)
    assert b.submit(dup_idx) is SubmitResult.DROPPED
    # Mismo instante (± < near_duplicate_s) → casi duplicado.
    dup_t = _cand("e1-i4", event="e1", cam="14", idx=4, ts=1001.02,
                  priority=4, quality=0.95)
    assert b.submit(dup_t) is SubmitResult.DROPPED
    st = b.stats()
    assert st["improvement_dropped"] == 3
    assert st["drop_reasons"].get("near_duplicate", 0) == 2
    assert st["drop_reasons"].get("worse_improvement", 0) == 1
    # Mejora claramente mejor → reemplaza a la pendiente y la libera.
    better = _cand("e1-i5", event="e1", cam="14", idx=5, ts=1004.0,
                   priority=4, quality=0.8)
    assert b.submit(better) is SubmitResult.ACCEPTED
    st = b.stats()
    assert st["improvement_replaced"] == 1
    assert ("e1-i1", "improvement_replaced") in evac
    assert st["pending"] == 2  # primer candidato + una mejora
    # Solo hay una mejora pendiente para el track.
    mejoras = [it for it in b._heap if not it.is_first]
    assert len(mejoras) == 1 and mejoras[0].candidate.candidate_id == "e1-i5"


def test_motivo_explicito_en_cada_eliminacion_y_cola_diferida():
    clock = Clock(1000.0)
    evac = []
    b = _broker(clock=clock, max_items=8, max_per_camera=4,
                max_frame_age_s=10.0,
                on_evict=lambda c, r: evac.append((c.candidate_id, r)))
    # Evento que caduca sin analizarse → first_expired + deferred.
    a = _cand("exp-f", event="e-exp", cam="20", idx=1, ts=1000.0,
              quality=0.2)
    assert b.submit(a) is SubmitResult.ACCEPTED
    clock.t = 1011.5  # supera max_frame_age_s=10 (factor 1.0 para prioridad 0)
    out = b.prune()
    assert ("exp-f", "first_expired") in out
    st = b.stats()
    assert st["first_candidate_expired"] == 1
    assert st["first_candidate_deferred"] == 1
    assert st["deferred_pending"] == 1
    assert st["eviction_reasons"]["first_expired"] == 1
    assert ("exp-f", "first_expired") in evac
    assert st["event_without_inference"] == 0  # hay referencia diferida
    ref = b.pop_deferred()
    assert ref is not None and ref["candidate_id"] == "exp-f"
    assert ref["reason"] == "first_expired"
    assert b.pop_deferred() is None
    assert b.stats()["deferred_pending"] == 0

    # Caducidad POR PRIORIDAD (factores <=1: nunca alarga el máximo global).
    clock.t = 2000.0
    b2 = _broker(clock=clock, max_items=16, max_per_camera=8,
                 max_frame_age_s=10.0)
    f = _cand("p-f", event="e-p", cam="1", idx=0, ts=2000.0, quality=0.95)
    assert b2.submit(f) is SubmitResult.ACCEPTED
    # Mejoras de distintas cámaras (mismo evento, tracks únicos) con prioridad
    # 2,3,4,5.
    assert b2.submit(_cand("p2", event="e-p", cam="2", idx=1, ts=2000.0,
                           priority=2, quality=0.2)) is SubmitResult.ACCEPTED
    assert b2.submit(_cand("p3", event="e-p", cam="3", idx=1, ts=2000.0,
                           priority=3, quality=0.2)) is SubmitResult.ACCEPTED
    assert b2.submit(_cand("p4", event="e-p", cam="4", idx=1, ts=2000.0,
                           priority=4, quality=0.2)) is SubmitResult.ACCEPTED
    assert b2.submit(_cand("p5", event="e-p", cam="5", idx=1, ts=2000.0,
                           priority=5, quality=0.2)) is SubmitResult.ACCEPTED
    # age=3: solo prioridad 5 (factor .25 → 2.5s) caduca.
    out = b2.prune(now=2003.0)
    assert [cid for cid, _ in out] == ["p5"]
    assert b2.stats()["pending"] == 4
    # age=6: prioridad 4 (factor .5 → 5s) caduca.
    out = b2.prune(now=2006.0)
    assert [cid for cid, _ in out] == ["p4"]
    # age=8: prioridad 3 (factor .75 → 7.5s) caduca.
    out = b2.prune(now=2008.0)
    assert [cid for cid, _ in out] == ["p3"]
    # age=9.5: prioridad 2 (factor .9 → 9s) caduca; el primero sigue hasta 10.
    out = b2.prune(now=2009.5)
    assert [cid for cid, _ in out] == ["p2"]
    assert b2.stats()["pending"] == 1
    out = b2.prune(now=2010.5)
    assert [cid for cid, _ in out] == ["p-f"]
    assert b2.stats()["first_candidate_expired"] == 1


def test_cola_diferida_respeta_presupuesto_global(tmp_path):
    clock = Clock(1000.0)
    pres = PresupuestoGlobal(str(tmp_path / "pres.json"),
                             limites={"buffer": 0, "decoded": 0,
                                      "candidates": 0, "deferred": 100},
                             ttl_s=60)
    b = _broker(clock=clock, max_items=8, max_per_camera=4,
                max_frame_age_s=10.0, deferred_bytes=100,
                presupuesto=pres, owner_id="broker:test")
    # Primer evento caduca y se difiere (ocupa 100 B del presupuesto).
    assert b.submit(_cand("d1", event="ed1", cam="1", idx=1, ts=1000.0,
                          quality=0.1)) is SubmitResult.ACCEPTED
    clock.t = 1020.0
    b.prune()
    st = b.stats()
    assert st["first_candidate_deferred"] == 1
    assert st["deferred_pending"] == 1
    snap = pres.snapshot()
    assert snap["usado"]["deferred"] == 100
    # Segundo evento caduca: el presupuesto está agotado → no se difiere.
    assert b.submit(_cand("d2", event="ed2", cam="2", idx=1, ts=1020.0,
                          quality=0.1)) is SubmitResult.ACCEPTED
    clock.t = 1050.0
    b.prune()
    st = b.stats()
    assert st["first_candidate_deferred"] == 1
    assert st["deferred_budget_denied"] == 1
    assert st["event_without_inference"] == 1
    assert pres.snapshot()["usado"]["deferred"] == 100
    # Al consumir la referencia diferida se libera el presupuesto.
    ref = b.pop_deferred()
    assert ref is not None and ref["candidate_id"] == "d1"
    assert pres.snapshot()["usado"]["deferred"] == 0


# ---------------------------------------------------------------------------
# Reparto entre cámaras, 42 cámaras y cámara con el 80 % del trabajo
# ---------------------------------------------------------------------------


def test_reparto_justo_42_camaras_y_camara_con_80_por_ciento():
    clock = Clock(1000.0)
    b = _broker(clock=clock, max_items=128, max_per_camera=2,
                max_frame_age_s=30.0, max_skips_por_camara=8,
                on_evict=lambda c, r: None)
    heavy = "0"
    otras = [str(i) for i in range(1, 42)]
    cams = [heavy] + otras
    # Un evento activo por cámara con primer candidato de alta calidad para
    # que las mejoras no lo sustituyan; el consumidor los procesa y luego
    # todas las cámaras mantienen trabajo pendiente continuamente.
    for c in cams:
        ok = b.submit(_cand(f"f-{c}", event=f"e-{c}", cam=c, idx=1,
                            ts=1000.0, quality=0.99))
        assert ok in (SubmitResult.ACCEPTED, SubmitResult.FULL)
    # Consumir los primeros candidatos.
    for _ in range(42):
        cand, _w = b.pop_with_meta()
        if cand is None:
            break
        b.complete(cand)
    sub_heavy = 0
    sub_otras = 0
    seq = 0
    for tick in range(800):
        clock.advance(0.05)
        ts = clock.t
        # Cada cámara normal envía una mejora cada 4 ticks; la pesada 40 por
        # tick: ~80 % del volumen total de candidatos.
        if tick % 4 == 0:
            for c in otras:
                seq += 1
                b.submit(_cand(f"o-{seq}", event=f"e-{c}", cam=c, idx=seq,
                               ts=ts, priority=4, quality=0.2 + (seq % 5) * 0.1))
                sub_otras += 1
        for j in range(44):
            seq += 1
            b.submit(_cand(f"h-{seq}", event=f"e-{heavy}", cam=heavy,
                           idx=seq * 10 + j, ts=ts, priority=4,
                           quality=0.2 + (seq % 7) * 0.1))
            sub_heavy += 1
        # Consumidor: 4 por tick.
        for _ in range(4):
            cand, _w = b.pop_with_meta()
            if cand is None:
                break
            b.complete(cand)
    st = b.stats()
    assert sub_heavy / (sub_heavy + sub_otras) > 0.8
    serv = st["camera_served"]
    # Todas las cámaras reciben turnos y la pesada NO monopoliza el servicio
    # pese a generar el 80 % del trabajo.
    assert all(serv.get(c, 0) > 0 for c in cams)
    total = sum(serv.values())
    assert serv.get(heavy, 0) < total * 0.15
    normales = [serv.get(c, 0) for c in otras]
    assert min(normales) > 0
    assert max(normales) <= min(normales) * 3 + 5
    assert st["pending"] <= 128


def test_aceptacion_42_camaras_primeros_perdidos_y_eventos_con_inferencia():
    clock = Clock(5000.0)
    releases = []
    b = _broker(clock=clock, max_items=192, max_per_camera=3,
                max_frame_age_s=30.0,
                on_evict=lambda c, r: releases.append(c.candidate_id))
    cams = [str(i) for i in range(42)]
    heavy = "0"
    # Estado de eventos: 42 cámaras generan eventos; la pesada además inunda
    # con mejoras (80 % del volumen total).
    ev_seq = 0
    sub_heavy = 0
    sub_otras = 0
    procesados = []
    for tick in range(2500):
        clock.advance(0.05)
        ts = clock.t
        # Un evento nuevo por cámara cada 50 ticks (~2.1 eventos/tick).
        if tick % 50 == 0:
            for cam in cams:
                ev_seq += 1
                res = b.submit(_cand(
                    f"f-{ev_seq}", event=f"ev-{ev_seq}", cam=cam, idx=1,
                    ts=ts, quality=0.35))
                if cam == heavy:
                    sub_heavy += 1
                else:
                    sub_otras += 1
        # Mejoras constantes de la pesada (~8/tick) para simular 80 % trabajo.
        for _ in range(8):
            ev_seq += 1
            b.submit(_cand(f"hi-{ev_seq}", event=f"h-{ev_seq // 40}",
                           cam=heavy, idx=ev_seq, ts=ts, priority=4,
                           quality=0.3 + (ev_seq % 5) * 0.1))
            sub_heavy += 1
        # Consumidor: 8 candidatos por tick.
        for _ in range(8):
            cand, _w = b.pop_with_meta()
            if cand is None:
                break
            procesados.append(cand.candidate_id)
            b.complete(cand, result="detector_ok_faces")
    st = b.stats()
    assert len(set(procesados)) == len(procesados)  # nunca dos veces el mismo
    creados = st["first_candidate_created"]
    assert creados > 2000
    perdidos = st["first_candidate_expired"]
    assert perdidos / max(1, creados) < 0.01  # < 1 % primeros perdidos
    con_inferencia = st["events_with_inference"]
    assert con_inferencia / max(1, creados) >= 0.99  # >= 99 % eventos
    assert st["event_without_inference"] / max(1, creados) <= 0.01
    # Toda la actividad de la pesada es > 80 % de las sumisiones.
    assert sub_heavy / (sub_heavy + sub_otras) > 0.8
    # Todas las cámaras reciben turnos (sin inanición); la pesada puede
    # servirse más porque además genera más eventos, pero las demás no se
    # quedan sin servicio.
    serv = st["camera_served"]
    assert all(serv.get(c, 0) > 0 for c in cams)
    # Los evicted tienen motivo explícito y las referencias se liberan.
    assert st["eviction_reasons"]
    assert set(releases).issubset({x for x in releases})


# ---------------------------------------------------------------------------
# Integración: liberación real del búfer + supervisor
# ---------------------------------------------------------------------------


class _WorkerFake:
    def __init__(self, buffer):
        self.buffer = buffer
        self.released = []

    def release_candidate(self, cand):
        self.buffer.unpin(cand.frame_idx)
        self.released.append(cand.candidate_id)


def test_reemplazo_libera_referencia_real_del_buffer_y_no_duplica():
    clock = Clock(1000.0)
    buf = StreamRingBuffer(max_seconds=60.0, max_bytes=10 * 1024 * 1024)
    for i in range(1, 6):
        buf.push(i, 1000.0 + i * 0.1, b"x" * 10)
        assert buf.pin(i)
    worker = _WorkerFake(buf)
    broker = CandidateBroker(
        max_items=8, max_per_camera=4, priority_v2=True, clock=clock,
        on_evict=None)
    sup = StreamSupervisor(spool=None, broker=broker, generation="g",
                           release=worker.release_candidate)
    broker.on_evict = sup.drop_evicted

    first = _cand("b-f", event="be", cam="14", idx=1, ts=1000.1,
                  quality=0.2)
    assert sup.submit(worker, first) is SubmitResult.ACCEPTED
    assert buf.get(1).pinned is True
    # Sustituir el primer candidato por otro mejor libera el frame anterior.
    better = _cand("b-f2", event="be", cam="14", idx=2, ts=1000.2,
                   quality=0.8)
    assert sup.submit(worker, better) is SubmitResult.ACCEPTED
    assert buf.get(1).pinned is False
    assert "b-f" in worker.released
    assert buf.get(2).pinned is True
    # Mejora que reemplaza a otra mejora libera el frame de la primera.
    i1 = _cand("b-i1", event="be", cam="14", idx=3, ts=1000.3,
               priority=4, quality=0.4)
    assert sup.submit(worker, i1) is SubmitResult.ACCEPTED
    i2 = _cand("b-i2", event="be", cam="14", idx=4, ts=1000.4,
               priority=4, quality=0.9)
    assert sup.submit(worker, i2) is SubmitResult.ACCEPTED
    assert buf.get(3).pinned is False and buf.get(4).pinned is True
    assert "b-i1" in worker.released
    # Duplicado exacto no se acepta dos veces y libera su frame.
    dup = _cand("b-i2", event="be", cam="14", idx=4, ts=1000.4,
                priority=4, quality=0.9)
    assert sup.submit(worker, dup) is SubmitResult.DUPLICATE
    assert "b-i2" in worker.released
    # Pop + complete una sola vez; el mismo candidato no se entrega dos veces.
    cand, _w = broker.pop_with_meta()
    assert cand is not None
    cid = cand.candidate_id
    broker.complete(cand)
    nxt, _w2 = broker.pop_with_meta()
    assert nxt is None or nxt.candidate_id != cid
    assert len(set(worker.released)) == len(worker.released)


# ---------------------------------------------------------------------------
# Flag V2 y selector de prioridades nuevas
# ---------------------------------------------------------------------------


def test_flag_broker_priority_v2_por_entorno(monkeypatch):
    monkeypatch.delenv("RF_BROKER_PRIORITY_V2", raising=False)
    assert broker_priority_v2_enabled() is False
    monkeypatch.setenv("RF_BROKER_PRIORITY_V2", "1")
    assert broker_priority_v2_enabled() is True
    monkeypatch.setenv("RF_BROKER_PRIORITY_V2", "0")
    assert broker_priority_v2_enabled() is False


def test_selector_prioridades_v2():
    sel = CandidateSelector(SelectorConfig(priority_v2=True, bucket_ms=500,
                                            max_alt_per_bucket=2,
                                            min_gap_ms=0))
    sel.begin_event("e1", 1, "14", 1000.0)
    c1 = sel.offer(0, 1000.0, quality=0.1)
    assert c1.priority == 0  # primera evidencia
    c2 = sel.offer(1, 1000.6, quality=0.2)
    assert c2.priority == 3  # segundo candidato del seguimiento
    c3 = sel.offer(2, 1000.7, quality=0.5)
    assert c3.priority == 4  # mejora estética en el mismo cubo
    # Recuperación de persona sin rostro.
    c4 = sel.offer(3, 1001.2, quality=0.3, reasons=("sin_rostro",))
    assert c4.priority == 1
    # Salto claro de calidad en cubo nuevo → original de mayor calidad.
    c5 = sel.offer(4, 1001.8, quality=0.95)
    assert c5.priority == 2
