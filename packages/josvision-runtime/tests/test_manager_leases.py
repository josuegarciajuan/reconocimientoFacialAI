"""API de leases del servicio autonomo + aislamiento JVR1 real (in-process)."""
import sys
import os
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_LABS = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "labs", "josvision", "tests"))
if _LABS not in sys.path:
    sys.path.insert(0, _LABS)

from runtime_harness import ServiceHarness, WSClient, lifetime_body  # noqa: E402


class FakeClock:
    def __init__(self, t=5000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += float(dt)


def _ws(harness, lease):
    t = lease["transport"]
    q = urllib.parse.urlencode({"channel": t["channel"], "mode": "video",
                                "token": t["ticket"]})
    return WSClient(harness.manager.transport.port, "/ws?" + q)


# --------------------------------------------------------------------------
# API de leases y adquisicion atomica
# --------------------------------------------------------------------------
def test_v1_leases_sequential_and_payload_is_safe():
    h = ServiceHarness()
    try:
        code, a = h.call("POST", "/v1/leases", lifetime_body())
        code2, b = h.call("POST", "/v1/leases", lifetime_body())
        assert code == 200 and code2 == 200
        assert a["lease_id"] != b["lease_id"]
        assert a["runtime_id"] == b["runtime_id"]
        assert a["channel"] == b["channel"]
        assert a["heartbeat_interval_s"] == 2.0 and a["ttl_s"] == 6.0
        assert a["transport"]["ticket"]
        assert "runtime_key" in a
        # No se exponen URLs privadas ni secretos en el payload de lease.
        blob = str(a).lower()
        assert "http://" not in blob and "rtsp://" not in blob
        assert "password" not in blob and "client_secret" not in blob
        assert "api_key" not in blob
        raw = h.call("GET", "/status")[1]
        assert len(raw["runtimes"]) == 1
        assert len(raw["leases"]) == 2
    finally:
        h.stop()


def test_concurrent_post_creates_exactly_one_runtime():
    h = ServiceHarness(lease_grace_s=0)
    try:
        n = 6
        barrier = threading.Barrier(n)

        def create(_i):
            barrier.wait()
            return h.call("POST", "/v1/leases", lifetime_body())

        with ThreadPoolExecutor(max_workers=n) as ex:
            results = list(ex.map(create, range(n)))
        assert all(code == 200 for code, _ in results)
        leases = [data for _, data in results]
        assert len({l["lease_id"] for l in leases}) == n
        assert len({l["runtime_id"] for l in leases}) == 1
        status = h.call("GET", "/status")[1]
        assert len(status["runtimes"]) == 1
        assert len(status["leases"]) == n
        assert status["runtimes"][0]["active_leases"] == n
    finally:
        h.stop()


def test_lease_heartbeat_and_ttl_isolated_with_clock():
    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_heartbeat_interval_s=2.0,
                       lease_grace_s=0.0, clock_s=clock)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        # t+4: heartbeat de A; B sin renovar expira en t+6.
        clock.advance(4.0)
        code, hb = h.call("POST", f"/v1/leases/{a['lease_id']}/heartbeat", {})
        assert code == 200 and hb["renewed"] is True
        clock.advance(3.0)  # t+7
        out = h.manager._leases.sweep()
        assert b["lease_id"] in out["expired"]
        assert a["lease_id"] not in out["expired"]
        assert h.call("GET", f"/v1/leases/{a['lease_id']}")[0] == 200
        assert h.call("GET", f"/v1/leases/{b['lease_id']}")[0] == 404
        # Expiracion de la ultima lease recolecta el runtime.
        clock.advance(10.0)
        out2 = h.manager._leases.sweep()
        assert out2["closed_runtimes"] == [a["runtime_id"]]
        status = h.call("GET", "/status")[1]
        assert status["runtimes"] == [] and status["leases"] == []
    finally:
        h.stop()


def test_heartbeat_expired_lease_returns_404_and_delete_idempotent():
    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_grace_s=0.0, clock_s=clock)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        clock.advance(10.0)
        assert h.call("POST", f"/v1/leases/{a['lease_id']}/heartbeat", {})[0] == 404
        # DELETE es idempotente (200 repetido).
        assert h.call("DELETE", f"/v1/leases/{a['lease_id']}")[0] == 200
        assert h.call("DELETE", f"/v1/leases/{a['lease_id']}")[0] == 200
        h.manager._leases.sweep()
        assert h.call("GET", "/status")[1]["runtimes"] == []
    finally:
        h.stop()


# --------------------------------------------------------------------------
# 3. Aislamiento real: dos consumidores comparten runtime, cierre aislado
# --------------------------------------------------------------------------
def test_two_consumers_share_runtime_and_closing_one_does_not_affect_other():
    h = ServiceHarness(lease_grace_s=0)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        assert a["runtime_id"] == b["runtime_id"]
        ws_a = _ws(h, a)
        ws_b = _ws(h, b)
        try:
            assert ws_a.ok and ws_b.ok
            fa = ws_a.recv_frame_message(timeout=5.0)
            fb = ws_b.recv_frame_message(timeout=5.0)
            assert fa is not None and fb is not None
            # Cerrar la lease A no interrumpe a B.
            assert h.call("DELETE", f"/v1/leases/{a['lease_id']}")[0] == 200
            ws_a.close()
            seq_b0 = fb[1]["frame"]["seq"]
            got_after = False
            end = time.time() + 2.0
            while time.time() < end:
                msg = ws_b.recv_frame_message(timeout=1.0)
                if msg and msg[1]["frame"]["seq"] > seq_b0:
                    got_after = True
                    break
            assert got_after, "B dejo de recibir JVR1 tras cerrar A"
            assert h.call("GET", "/status")[1]["leases"]
            # B es la ultima lease: cerrarla cierra el runtime.
            assert h.call("DELETE", f"/v1/leases/{b['lease_id']}")[0] == 200
            status = h.call("GET", "/status")[1]
            assert status["leases"] == [] and status["runtimes"] == []
        finally:
            ws_a.close()
            ws_b.close()
    finally:
        h.stop()


def test_frame_image_and_pose_same_frame_id_and_sequence():
    h = ServiceHarness(lease_grace_s=0)
    try:
        _, lease = h.call("POST", "/v1/leases", lifetime_body())
        ws = _ws(h, lease)
        try:
            msg = ws.recv_frame_message(timeout=5.0)
            assert msg is not None, "no se recibio ningun frame JVR1"
            kind, meta, body = msg
            assert kind == "binary" and meta.get("type") == "frame"
            frame = meta["frame"]
            assert frame.get("frame_id") and isinstance(frame.get("seq"), int)
            # Imagen y postura en el MISMO mensaje con la MISMA identidad.
            assert "pose" in meta and isinstance(meta["pose"], dict)
            assert body[:2] == b"\xff\xd8", "payload no es JPEG"
            # La observacion del runtime no reporta desajustes identidad-postura.
            _, data = h.call("GET", f"/v1/leases/{lease['lease_id']}")
            assert data["status"]["metrics"]["identity_mismatches"] == 0
            # Dos frames consecutivos mantienen coherencia y secuencia creciente.
            seq0 = frame["seq"]
            msg2 = ws.recv_frame_message(timeout=5.0)
            assert msg2 is not None and msg2[1]["frame"]["seq"] > seq0
            assert msg2[1]["frame"]["frame_id"] != frame["frame_id"]
        finally:
            ws.close()
    finally:
        h.stop()


def test_ticket_renewable_reconnect_without_duplicate_engine():
    h = ServiceHarness(lease_grace_s=0)
    try:
        _, lease = h.call("POST", "/v1/leases", lifetime_body())
        code, t = h.call("POST", f"/v1/leases/{lease['lease_id']}/ticket", {})
        assert code == 200 and t["transport"]["ticket"]
        t2 = t["transport"]
        q = urllib.parse.urlencode({"channel": t2["channel"], "mode": "video",
                                    "token": t2["ticket"]})
        ws = WSClient(h.manager.transport.port, "/ws?" + q)
        try:
            assert ws.ok
            msg = ws.recv_frame_message(timeout=5.0)
            assert msg is not None
        finally:
            ws.close()
        status = h.call("GET", "/status")[1]
        assert len(status["runtimes"]) == 1
        assert status["runtimes"][0]["runtime_id"] == lease["runtime_id"]
    finally:
        h.stop()


def test_recreate_after_expiry_creates_new_runtime_and_works():
    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_grace_s=0.0, clock_s=clock)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        clock.advance(10.0)
        h.manager._leases.sweep()
        assert h.call("GET", "/status")[1]["runtimes"] == []
        assert h.call("POST", f"/v1/leases/{a['lease_id']}/ticket", {})[0] == 404
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        assert b["runtime_id"] != a["runtime_id"]
        assert h.call("GET", "/status")[1]["runtimes"]
    finally:
        h.stop()


def test_old_sessions_endpoints_are_lease_adapters_not_destructive():
    h = ServiceHarness(lease_grace_s=0)
    try:
        code, resp = h.call("POST", "/sessions", lifetime_body())
        assert code == 200 and resp["ok"] is True
        sid = resp["session"]["session_id"]
        assert sid == resp["session"]["lease_id"]
        _, second = h.call("POST", "/sessions", lifetime_body())
        sid2 = second["session"]["session_id"]
        assert sid != sid2  # cada adquisicion es una lease distinta
        # Cerrar el adaptador de una sesion solo libera su lease, no el motor de la otra.
        assert h.call("DELETE", f"/sessions/{sid}")[0] == 200
        assert h.call("GET", "/status")[1]["runtimes"]
        assert h.call("GET", f"/sessions/{sid2}")[0] == 200
    finally:
        h.stop()
