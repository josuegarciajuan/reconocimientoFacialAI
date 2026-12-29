"""Un permiso de ejecución concedido no puede ser anulado por la cola."""
from __future__ import annotations

from motor.core.rescue_queue import RescueQueue
from motor.core.resource_governor import ResourceGovernor


def _request(skey="1:24:test", ts=100.0):
    return {"generation": "g1", "session_key": skey, "ts": ts,
            "reason": "accumulating:1", "camera_id": "24", "local_id": 1}


def test_en_alto_el_permiso_explicito_despacha():
    gov = ResourceGovernor(reloj=lambda: 100.0)
    gov.estado = "ALTO"
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    assert gov.permite_trickle("rescue", prioridad=7, ahora=100.0)
    job = q.pop(now=100.0, governor=gov, governor_ok=True)
    assert job is not None
    assert job.session_key == "1:24:test"
    assert q.drain_expired(now=131.0) == []


def test_sin_permiso_no_despacha_y_caduca():
    gov = ResourceGovernor(reloj=lambda: 100.0)
    gov.estado = "CRITICO"
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    assert q.pop(now=100.0, governor=gov, governor_ok=False) is None
    assert len(q.drain_expired(now=131.0)) == 1


def test_pausa_manual_sigue_bloqueando_aunque_haya_permiso():
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    q.pause("manual")
    assert q.pop(now=101.0, governor_ok=True) is None


def _pump(gov, q, *, now=100.0, credit=0, until=0.0):
    """Ejecuta el despacho real del worker con dependencias mínimas."""
    import threading
    from types import SimpleNamespace
    from motor.stream_inference_worker import InferenceWorker

    submitted = []

    class _Ex:
        def submit(self, fn, job):
            submitted.append(job)

    w = SimpleNamespace(
        _rescue_pump_lock=threading.Lock(),
        _rescue_enabled=lambda: True,
        _rescue_queue_obj=lambda: q,
        _rescue_metrics_obj=lambda: SimpleNamespace(start=lambda: None),
        _rescue_now=lambda: now,
        _rescue_inflight=0,
        resource_governor=gov,
        _rescue_sync_legacy=lambda: None,
        _rescue_executor=_Ex(),
        _rescue_run_job=lambda job: None,
        _recovery_pump_async=lambda: None,
        _rescue_trickle_credit=credit,
        _rescue_trickle_credit_until=until,
    )
    InferenceWorker._rescue_pump(w)
    return submitted, w


def test_credito_vigente_despacha_en_alto_y_se_consume():
    gov = ResourceGovernor(reloj=lambda: 100.0)
    gov.estado = "ALTO"
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    submitted, w = _pump(gov, q, credit=1, until=200.0)
    assert len(submitted) == 1
    assert w._rescue_trickle_credit == 0


def test_credito_caducado_no_despacha_si_el_estado_no_lo_permite():
    gov = ResourceGovernor(reloj=lambda: 100.0)
    gov.estado = "MODERADO"
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    # Crédito vencido en un estado que no permite prioridad 7 ni goteo.
    submitted, w = _pump(gov, q, credit=1, until=50.0)
    assert submitted == []
    assert w._rescue_trickle_credit == 0


def test_credito_previo_no_despacha_en_critico():
    gov = ResourceGovernor(reloj=lambda: 100.0)
    gov.estado = "CRITICO"
    q = RescueQueue(clock=lambda: 100.0, max_age_s=30.0)
    assert q.enqueue(_request(), now=100.0).ok
    submitted, w = _pump(gov, q, credit=1, until=200.0)
    assert submitted == []
    assert w._rescue_trickle_credit == 0
