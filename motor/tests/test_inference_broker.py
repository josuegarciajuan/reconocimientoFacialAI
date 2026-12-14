"""Tests del broker de inferencia: frescura, prioridad y backpressure real.

El broker usa `clock` inyectable: los fixtures viven en un instante fijo y la
edad del fotograma se controla moviendo el reloj.
"""
from __future__ import annotations

from motor.core.inference_broker import CandidateBroker, SubmitResult
from motor.core.pipeline_contracts import CandidatePriority, FrameCandidate

NOW = 1000.0


def _cand(cid: str, priority: int = int(CandidatePriority.NEW_EVENT),
          cam: str = "17", ts: float = NOW, frame_idx: int = 0) -> FrameCandidate:
    return FrameCandidate(
        candidate_id=cid,
        event_id="evt",
        local_id=1,
        camera_id=cam,
        frame_idx=frame_idx,
        frame_ts=ts,
        bucket_idx=0,
        priority=priority,
    )


def _broker(**kw) -> CandidateBroker:
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("max_items", 100)
    return CandidateBroker(**kw)


def test_accept_then_duplicate():
    b = _broker()
    assert b.submit(_cand("a")) == SubmitResult.ACCEPTED
    assert b.submit(_cand("a")) == SubmitResult.DUPLICATE
    assert b.stats()["accepted"] == 1
    assert b.stats()["duplicates"] == 1


def test_priority_order_alarm_first():
    # Cámaras distintas: el orden por prioridad se mide sin reemplazos.
    b = _broker()
    b.submit(_cand("bg", int(CandidatePriority.BACKGROUND), cam="1"))
    b.submit(_cand("new", int(CandidatePriority.NEW_EVENT), cam="2"))
    b.submit(_cand("alarm", int(CandidatePriority.ALARM), cam="3"))
    order = [b.pop().candidate_id for _ in range(3)]
    assert order == ["alarm", "new", "bg"]


def test_per_camera_cap_replaces_oldest_equivalent():
    evicted: list[tuple[str, str]] = []
    b = _broker(max_per_camera=2, on_evict=lambda c, r: evicted.append((c.candidate_id, r)))
    assert b.submit(_cand("c1")) == SubmitResult.ACCEPTED
    assert b.submit(_cand("c2")) == SubmitResult.ACCEPTED
    # Un tercer fotograma del mismo evento reemplaza al más antiguo.
    assert b.submit(_cand("c3")) == SubmitResult.ACCEPTED
    assert b.pending() == 2
    assert evicted == [("c1", "replaced")]
    ids = sorted(b.stats()["pending_by_camera"].keys())
    assert ids == ["17"]
    assert b.stats()["dropped_replaced"] == 1


def test_newest_wins_for_same_camera():
    b = _broker(max_per_camera=1)
    b.submit(_cand("old", ts=NOW - 1.0, frame_idx=1))
    b.submit(_cand("new", ts=NOW, frame_idx=2))
    assert b.pop().candidate_id == "new"


def _cand_ev(cid: str, ev: str, priority: int = int(CandidatePriority.POSSIBLE_NEW_PERSON),
             cam: str = "17") -> FrameCandidate:
    return FrameCandidate(
        candidate_id=cid, event_id=ev, local_id=1, camera_id=cam,
        frame_idx=0, frame_ts=NOW, bucket_idx=0, priority=priority)


def test_sole_candidate_of_other_event_is_not_evicted():
    """Otro pase distinto no puede vaciar de frames el único pase pendiente."""
    b = _broker(max_per_camera=2)
    assert b.submit(_cand_ev("a1", "evtA")) == SubmitResult.ACCEPTED
    assert b.submit(_cand_ev("b1", "evtB")) == SubmitResult.ACCEPTED
    # Llega C: A y B son únicos de su evento -> no se evicta ninguno.
    assert b.submit(_cand_ev("c1", "evtC")) == SubmitResult.DROPPED
    st = b.stats()
    assert st["dropped_protected"] == 1
    assert st["dropped_replaced"] == 0
    assert b.pending() == 2


def test_same_event_can_still_replace_its_own_oldest():
    b = _broker(max_per_camera=2)
    assert b.submit(_cand_ev("a1", "evtA")) == SubmitResult.ACCEPTED
    assert b.submit(_cand_ev("b1", "evtB")) == SubmitResult.ACCEPTED
    # Mismo evento que A: la evidencia del pase A sigue viva (frame más nuevo).
    assert b.submit(_cand_ev("a2", "evtA")) == SubmitResult.ACCEPTED
    assert b.pending() == 2
    ids = []
    while True:
        c = b.pop()
        if c is None:
            break
        ids.append(c.candidate_id)
        b.complete(c)
    assert sorted(ids) == ["a2", "b1"]


def test_less_urgent_candidate_never_evicts_more_urgent_one():
    evicted: list[str] = []
    b = _broker(max_per_camera=1, on_evict=lambda c, r: evicted.append(c.candidate_id))
    b.submit(_cand("alarm", int(CandidatePriority.ALARM)))
    assert b.submit(_cand(
        "improve", int(CandidatePriority.QUALITY_IMPROVEMENT))) == SubmitResult.DROPPED
    assert evicted == []          # el ALARM sigue en la cola
    assert b.pending() == 1
    assert b.stats()["dropped_worse"] == 1


def test_stale_candidate_is_rejected_before_queueing():
    b = _broker(max_frame_age_s=30.0)
    stale = _cand("viejo", ts=NOW - 45.0)
    assert b.submit(stale) == SubmitResult.STALE
    assert b.pending() == 0
    assert b.stats()["dropped_stale"] == 1


def test_stale_items_are_pruned_before_pop():
    t = {"now": NOW}
    b = CandidateBroker(max_items=10, max_per_camera=2,
                        max_frame_age_s=30.0, clock=lambda: t["now"])
    b.submit(_cand("a", ts=t["now"] - 5.0))
    t["now"] += 40.0             # el pendiente caduca
    assert b.pop() is None
    assert b.pending() == 0
    assert b.stats()["dropped_stale"] >= 1


def test_one_inference_in_flight_per_camera():
    b = _broker()
    b.submit(_cand("a1", cam="17"))
    b.submit(_cand("a2", cam="17"))
    b.submit(_cand("b1", cam="24"))
    first = b.pop()
    assert first.candidate_id == "a1"
    # La misma cámara no puede tener dos inferencias a la vez...
    second = b.pop()
    assert second.candidate_id == "b1"
    # ...y el resto espera a que se complete la primera.
    assert b.pop() is None
    b.complete(first)
    assert b.pop().candidate_id == "a2"


def test_complete_frees_in_flight_and_camera():
    b = _broker()
    b.submit(_cand("a"))
    c = b.pop()
    b.complete(c)
    assert b.in_flight() == 0
    assert b.stats()["in_flight_cameras"] == 0


def test_requeue_puts_back_in_flight_candidate():
    b = _broker()
    b.submit(_cand("a"))
    c = b.pop()
    b.requeue(c, priority=int(CandidatePriority.ALARM))
    assert b.in_flight() == 0
    again = b.pop()
    assert again is not None and again.candidate_id == "a"


def test_completed_candidate_stays_deduped():
    b = _broker()
    c = _cand("a")
    b.submit(c)
    b.complete(b.pop())
    assert b.submit(c) == SubmitResult.DUPLICATE


def test_oldest_pending_and_frame_age():
    t = {"now": NOW}
    b = CandidateBroker(max_items=10, max_per_camera=2, clock=lambda: t["now"])
    assert b.oldest_pending_age_s() == 0.0
    b.submit(_cand("a", ts=t["now"] - 4.0))
    t["now"] += 2.0
    assert b.oldest_pending_age_s() >= 1.9
    assert b.oldest_frame_age_s() >= 5.9
    assert b.stats()["oldest_frame_age_s"] >= 5.9


def test_concurrent_submit_is_consistent_and_bounded():
    import threading

    b = _broker(max_items=32, max_per_camera=2)

    def worker(n):
        for i in range(50):
            b.submit(_cand(f"t{n}-{i}", cam=str(n), frame_idx=i))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    st = b.stats()
    assert st["pending"] <= 4 * 2
    # Nada se pierde en silencio: cada admitido está pendiente, completado o
    # fue retirado por capacidad (contabilizado como reemplazo).
    assert b.accepted == b.pending() + b.completed + st["dropped_replaced"]


def test_flood_keeps_queue_and_memory_bounded():
    """Sobrecarga sintética: el productor va 100× más rápido que el consumidor."""
    b = _broker(max_items=16, max_per_camera=2)
    for i in range(5000):
        b.submit(_cand(f"f{i}", cam=f"cam{i % 6}", frame_idx=i))
    assert b.pending() <= 16
    # Lo que queda siempre es lo más reciente de cada cámara.
    frame_idxs = []
    while True:
        c = b.pop()
        if c is None:
            break
        frame_idxs.append(c.frame_idx)
        b.complete(c)
    assert frame_idxs and min(frame_idxs) > 5000 - 100


def test_recovers_after_saturation():
    b = _broker(max_items=16, max_per_camera=2)
    for i in range(200):
        b.submit(_cand(f"x{i}", cam="17", frame_idx=i))
    # El consumidor se pone al día: la cola converge a cero.
    while True:
        c = b.pop()
        if c is None:
            break
        b.complete(c)
    assert b.pending() == 0
    assert b.in_flight() == 0
    # Y vuelve a aceptar trabajo nuevo sin reiniciar nada.
    assert b.submit(_cand("nuevo", ts=NOW, frame_idx=999)) == SubmitResult.ACCEPTED


def test_overflow_prefers_durable_packet_only_for_recent_frames():
    persisted: list[str] = []
    t = {"now": NOW}
    b = CandidateBroker(max_items=1, max_per_camera=2, max_frame_age_s=300.0,
                        overflow_spool_age_s=10.0, clock=lambda: t["now"],
                        overflow_handler=lambda c: persisted.append(c.candidate_id))
    b.submit(_cand("alarm", int(CandidatePriority.ALARM), cam="1", ts=t["now"]))
    # Reciente pero poco urgente con la cola llena: paquete durable.
    b.submit(_cand("segundo", int(CandidatePriority.BACKGROUND), cam="2",
                   ts=t["now"]))
    assert persisted == ["segundo"]
    # Antiguo: no merece un paquete que nadie consume (se descarta).
    b.submit(_cand("viejo", int(CandidatePriority.BACKGROUND), cam="3",
                   ts=t["now"] - 20.0))
    assert persisted == ["segundo"]
    assert b.stats()["dropped_stale"] >= 1


def test_stats_and_clear():
    b = _broker()
    b.submit(_cand("a", cam="1"))
    b.submit(_cand("b", cam="2"))
    st = b.stats()
    assert st["pending"] == 2 and st["saturated"] is False
    assert st["max_per_camera"] == 2
    b.clear()
    assert b.pending() == 0 and b.in_flight() == 0
