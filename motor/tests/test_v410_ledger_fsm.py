#!/usr/bin/env python3
"""RF V4.10 — AC08/AC09: FSM durable, ACK real, revisiones y reinicio."""
from __future__ import annotations

import pytest

from motor.core.hq_request_ledger import (
    ACKED,
    DELIVERING,
    DELIVERY_FAILED,
    InvalidTransition,
    QUEUED,
    REJECTED_AMBIGUOUS,
    SNAPSHOT_RESERVED,
    DECODING,
    ANALYZED,
    WAITING_TAIL,
    HQRequestLedger,
)


def _ledger(tmp_path, **kw):
    return HQRequestLedger(str(tmp_path / "ledger.json"), **kw)


def _to_delivering(led, rid="r1"):
    led.transition(rid, WAITING_TAIL)
    led.transition(rid, SNAPSHOT_RESERVED)
    led.transition(rid, DECODING)
    led.transition(rid, ANALYZED)
    led.transition(rid, DELIVERING)


def test_ack_solo_desde_delivering_y_es_unico(tmp_path):
    led = _ledger(tmp_path)
    led.admit("r1", window_start=1.0, window_end=3.0, camera_id="1",
              session_key="1:1:7")
    # Sensibilidad: NO se puede marcar ACKED antes de DELIVERING.
    with pytest.raises(InvalidTransition):
        led.ack("r1")
    assert led.get("r1").state == QUEUED
    assert led.get("r1").published is False
    _to_delivering(led)
    res = led.ack("r1")
    assert res["status"] == "acked" and res["published"] is True
    st = led.get("r1")
    assert st.state == ACKED and st.published is True and st.ack_count == 1
    # Un ACK repetido no publica dos veces ni sale del terminal.
    again = led.ack("r1")
    assert again["status"] == "duplicate"
    assert led.get("r1").ack_count == 1
    with pytest.raises(InvalidTransition):
        led.transition("r1", QUEUED)


def test_reinicio_conserva_acked_y_no_duplica_publicacion(tmp_path):
    led = _ledger(tmp_path)
    led.admit("r1", window_start=1.0, window_end=3.0)
    _to_delivering(led)
    led.ack("r1")
    # Reinicio: se reconstruye desde disco.
    led2 = _ledger(tmp_path)
    st = led2.get("r1")
    assert st is not None and st.state == ACKED and st.published is True
    res = led2.ack("r1")
    assert res["status"] == "duplicate" and res["published"] is True
    assert led2.get("r1").ack_count == 1


def test_extension_crea_revision_inmutable_sin_tocar_la_anterior(tmp_path):
    led = _ledger(tmp_path)
    led.admit("r1", window_start=10.0, window_end=20.0, camera_id="1",
              session_key="s")
    rev1_hash = led.get("r1").revision_hashes[0]
    _to_delivering(led)
    led.ack("r1")
    assert led.get("r1").state == ACKED
    res = led.admit("r1", window_start=10.0, window_end=30.0, camera_id="1",
                    session_key="s")
    assert res["status"] == "extended" and res["revision"] == 2
    st = led.get("r1")
    assert st.state == QUEUED and st.revision == 2
    assert st.revision_hashes[0] == rev1_hash  # revisión 1 intacta
    assert len(st.revision_hashes) == 2
    # Reenvío idéntico: deduplicado, sin revisión nueva.
    dup = led.admit("r1", window_start=10.0, window_end=30.0)
    assert dup["status"] == "deduplicated" and dup["revision"] == 2


def test_nack_reintenta_y_terminal_acotado(tmp_path):
    led = _ledger(tmp_path, max_retries=2)
    led.admit("r1", window_start=1.0, window_end=3.0)
    for i in range(2):
        if i == 0:
            _to_delivering(led)
        else:
            led.transition("r1", DELIVERING)
        res = led.nack("r1", reason="broker_rechazo")
        assert res["status"] == "retry_queued"
        assert led.get("r1").state == QUEUED
    led.transition("r1", DELIVERING)
    res = led.nack("r1", reason="rechazo_final")
    assert res["status"] == "delivery_failed"
    assert led.get("r1").state == DELIVERY_FAILED
    assert led.is_terminal("r1") is True


def test_terminal_ambiguo_y_contabilidad(tmp_path):
    led = _ledger(tmp_path)
    led.admit("a", window_start=1.0, window_end=2.0)
    led.admit("b", window_start=1.0, window_end=2.0)
    led.transition("a", DELIVERING)
    led.ack("a")
    led.transition("b", REJECTED_AMBIGUOUS, reason="dos_pistas")
    acc = led.accounting()
    assert acc["admitted"] == 2 and acc["terminal"] == 2
    assert acc["pending"] == 0 and acc["balanced"] is True
    assert led.is_terminal("b") is True


def test_revision_obsoleta_se_rechaza(tmp_path):
    led = _ledger(tmp_path)
    led.admit("r1", window_start=1.0, window_end=2.0)
    led.admit("r1", window_start=1.0, window_end=5.0)
    with pytest.raises(InvalidTransition):
        led.transition("r1", DELIVERING, revision=1)
    led.transition("r1", DELIVERING, revision=2)
    with pytest.raises(InvalidTransition):
        led.ack("r1", revision=1)


def test_reinicio_expira_peticiones_no_terminales(tmp_path):
    led = _ledger(tmp_path)
    led.admit("old1", window_start=1.0, window_end=2.0)
    led.admit("old2", window_start=1.0, window_end=2.0)
    led.transition("old2", DELIVERING)
    led2 = _ledger(tmp_path)
    n = led2.expire_stale(reason="reinicio")
    assert n == 2
    assert led2.get("old1").state == "EXPIRED"
    assert led2.get("old2").state == "EXPIRED"
    assert led2.accounting()["pending"] == 0
    # Idempotente: una segunda pasada no cambia nada.
    assert led2.expire_stale(reason="reinicio") == 0
