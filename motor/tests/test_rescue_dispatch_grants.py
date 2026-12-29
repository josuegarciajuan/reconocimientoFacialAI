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
