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
                                "lease_id": t.get("lease_id", lease["lease_id"]),
                                "runtime_id": t.get("runtime_id", lease["runtime_id"]),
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
        q = urllib.parse.urlencode({
            "channel": t2["channel"], "mode": "video",
            "lease_id": t2.get("lease_id", lease["lease_id"]),
            "runtime_id": t2.get("runtime_id", lease["runtime_id"]),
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


# --------------------------------------------------------------------------
# 4. Ticket y WebSocket ligados a la lease exacta; revocacion y expiracion
# --------------------------------------------------------------------------
def _ws_path(lease):
    t = lease["transport"]
    q = urllib.parse.urlencode({
        "channel": t["channel"], "mode": "video",
        "lease_id": t.get("lease_id", lease["lease_id"]),
        "runtime_id": t.get("runtime_id", lease["runtime_id"]),
        "token": t["ticket"]})
    return "/ws?" + q


def _wait_close_code(ws, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        msg = ws.recv_message(timeout=0.5)
        if msg is None:
            continue
        if msg[0] == "close":
            return msg[1]
    return None


def test_released_lease_stops_consuming_and_cannot_reconnect_others_continue():
    h = ServiceHarness(lease_grace_s=0)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        assert a["runtime_id"] == b["runtime_id"]
        assert a["channel"] == b["channel"]
        old_path_a = _ws_path(a)
        ws_a = WSClient(h.manager.transport.port, old_path_a)
        ws_b = _ws(h, b)
        try:
            assert ws_a.ok and ws_b.ok
            fa = ws_a.recv_frame_message(timeout=5.0)
            fb = ws_b.recv_frame_message(timeout=5.0)
            assert fa is not None and fb is not None
            # Liberar A revoca SOLO la conexion de A.
            assert h.call("DELETE", f"/v1/leases/{a['lease_id']}")[0] == 200
            code = _wait_close_code(ws_a, timeout=3.0)
            assert code is not None, "la conexion WS de A no se cerro al liberar la lease"
            # A no puede reconectar con su ticket anterior aunque B siga activa
            # en el mismo channel/runtime.
            ws_a2 = WSClient(h.manager.transport.port, old_path_a)
            assert ws_a2.ok is False and "403" in ws_a2.handshake
            ws_a2.close()
            # B sigue recibiendo frames del mismo runtime.
            seq_b0 = fb[1]["frame"]["seq"]
            got = False
            end = time.time() + 3.0
            while time.time() < end:
                m = ws_b.recv_frame_message(timeout=1.0)
                if m and m[1]["frame"]["seq"] > seq_b0:
                    got = True
                    break
            assert got, "B dejo de recibir tras liberar la lease A"
            # Liberar B (ultima) cierra el runtime.
            assert h.call("DELETE", f"/v1/leases/{b['lease_id']}")[0] == 200
            st = h.call("GET", "/status")[1]
            assert st["leases"] == [] and st["runtimes"] == []
        finally:
            ws_a.close()
            ws_b.close()
    finally:
        h.stop()


def test_expired_lease_stops_consuming_without_reaper():
    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_heartbeat_interval_s=2.0,
                       lease_grace_s=0.0, clock_s=clock, start_reaper=False)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        old_path_a = _ws_path(a)
        ws_a = WSClient(h.manager.transport.port, old_path_a)
        ws_b = _ws(h, b)
        try:
            assert ws_a.ok and ws_b.ok
            assert ws_a.recv_frame_message(timeout=5.0) is not None
            fb = ws_b.recv_frame_message(timeout=5.0)
            assert fb is not None
            # Renovar B en t+4; A queda sin renovar y expira en t+6.
            clock.advance(4.0)
            assert h.call("POST", f"/v1/leases/{b['lease_id']}/heartbeat", {})[0] == 200
            clock.advance(3.0)  # t+7: A expirada, B viva hasta t+10
            # SIN llamar al reaper/sweep: el transporte valida vigencia exacta.
            code = _wait_close_code(ws_a, timeout=3.0)
            assert code is not None, "la conexion WS de A no se cerro al expirar"
            # A no puede reconectar, ni heartbeat/ticket, ni figurar activa.
            ws_a2 = WSClient(h.manager.transport.port, old_path_a)
            assert ws_a2.ok is False and "403" in ws_a2.handshake
            ws_a2.close()
            assert h.call("POST", f"/v1/leases/{a['lease_id']}/heartbeat", {})[0] == 404
            assert h.call("POST", f"/v1/leases/{a['lease_id']}/ticket", {})[0] == 404
            assert h.call("GET", f"/v1/leases/{a['lease_id']}")[0] == 404
            active_ids = {l["lease_id"] for l in h.call("GET", "/v1/leases")[1]["leases"]}
            assert a["lease_id"] not in active_ids
            assert b["lease_id"] in active_ids
            # B sigue recibiendo sin verse afectada.
            seq_b0 = fb[1]["frame"]["seq"]
            got = False
            end = time.time() + 3.0
            while time.time() < end:
                m = ws_b.recv_frame_message(timeout=1.0)
                if m and m[1]["frame"]["seq"] > seq_b0:
                    got = True
                    break
            assert got, "B dejo de recibir al expirar la lease A"
        finally:
            ws_a.close()
            ws_b.close()
        # Ahora tambien expira B (sin reaper); deja de recibir y no admite heartbeat.
        clock.advance(10.0)
        assert h.call("POST", f"/v1/leases/{b['lease_id']}/heartbeat", {})[0] == 404
        assert h.call("GET", "/v1/leases")[1]["leases"] == []
    finally:
        h.stop()


def test_ticket_is_bound_to_exact_lease_and_channel():
    h = ServiceHarness(lease_grace_s=0)
    try:
        _, a = h.call("POST", "/v1/leases", lifetime_body())
        _, b = h.call("POST", "/v1/leases", lifetime_body())
        ta = a["transport"]
        tb = b["transport"]
        assert ta["channel"] == tb["channel"]  # mismo channel/runtime
        assert ta["lease_id"] != tb["lease_id"]
        port = h.manager.transport.port

        def attempt(lease_id, runtime_id, channel, ticket):
            q = urllib.parse.urlencode({"channel": channel, "mode": "video",
                                        "lease_id": lease_id, "runtime_id": runtime_id,
                                        "token": ticket})
            ws = WSClient(port, "/ws?" + q)
            ws.close()
            return ws

        # Ticket de A usado con lease B (mismo channel/runtime): rechazado.
        bad = attempt(tb["lease_id"], tb["runtime_id"], tb["channel"], ta["ticket"])
        assert bad.ok is False and "403" in bad.handshake
        # Ticket de A usado con runtime equivocado: rechazado.
        bad2 = attempt(ta["lease_id"], "rts-otro", ta["channel"], ta["ticket"])
        assert bad2.ok is False and "403" in bad2.handshake
        # Ticket de A usado con otro channel: rechazado.
        bad3 = attempt(ta["lease_id"], ta["runtime_id"], "lab:otra", ta["ticket"])
        assert bad3.ok is False and "403" in bad3.handshake
        # Sin lease_id: rechazado (no se autoriza por channel suelto).
        q = urllib.parse.urlencode({"channel": ta["channel"], "mode": "video",
                                    "token": ta["ticket"]})
        bad4 = WSClient(port, "/ws?" + q)
        assert bad4.ok is False and "403" in bad4.handshake
        bad4.close()
        # El ticket correcto de la lease A si conecta.
        good = attempt(ta["lease_id"], ta["runtime_id"], ta["channel"], ta["ticket"])
        assert good.ok is True
    finally:
        h.stop()


# --------------------------------------------------------------------------
# 5. Fuentes genericas: sin coercion a mjpeg_http ni URLs del cliente
# --------------------------------------------------------------------------
def _snapshot_server():
    import http.server
    import io
    import threading as _threading
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (10, 200, 10)).save(buf, format="JPEG", quality=70)
    jpeg = buf.getvalue()
    state = {"requests": []}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            return

        def do_GET(self):
            state["requests"].append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(jpeg)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    _threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def test_generic_sources_preserve_real_kind_and_reject_unknown():
    from josvision_runtime.cameras import CameraResolver

    snap_srv, snap_state = _snapshot_server()
    resolver = CameraResolver({
        "lab": {"live_base": f"http://127.0.0.1:{snap_srv.server_address[1]}",
                "instances": ["lab"], "cameras": [7], "kind": "snapshot"},
        "raro": {"live_base": "http://127.0.0.1:9", "instances": ["lab"],
                 "cameras": [7], "kind": "webrtc_in"},
    }, env={})
    h = ServiceHarness(resolver=resolver, lease_grace_s=0)
    try:
        # Snapshot resuelto por el servidor: conserva kind real, sin coercion.
        body_snap = {"camera": {"source": "lab", "instance": "lab", "id": "7"},
                     "source": {}, "profile": "DIAGNOSTIC", "provider": "simulated"}
        code, snap = h.call("POST", "/v1/leases", body_snap)
        assert code == 200, snap
        assert snap["source_kind"] == "snapshot"
        assert snap["runtime_key"]["source_kind"] == "snapshot"
        assert snap["source_real"] is True
        # Synthetic (diagnostico) convive como OTRO kind/runtime, sin coercion.
        body_syn = {"camera": {"source": "lab", "instance": "lab", "id": "7"},
                    "source": {"kind": "synthetic", "diagnostic": True},
                    "profile": "DIAGNOSTIC", "provider": "simulated"}
        code2, syn = h.call("POST", "/v1/leases", body_syn)
        assert code2 == 200, syn
        assert syn["source_kind"] == "synthetic"
        assert syn["runtime_key"]["source_kind"] == "synthetic"
        assert syn["runtime_id"] != snap["runtime_id"]
        status = h.call("GET", "/status")[1]
        kinds = {r["source_kind"] for r in status["runtimes"]}
        assert kinds == {"snapshot", "synthetic"}
        # La URL resuelta del servidor se uso realmente para snapshot.
        assert snap_state["requests"], "snapshot no consulto la URL resuelta"
        # El frame de snapshot llega por JVR1 con su kind real.
        ws = _ws(h, snap)
        try:
            assert ws.ok
            msg = ws.recv_frame_message(timeout=5.0)
            assert msg is not None and msg[1]["frame"]["frame_id"]
        finally:
            ws.close()
        # kind desconocido en la peticion: error explicito, no degradacion.
        code3, err = h.call("POST", "/v1/leases", {
            "camera": {"source": "lab", "instance": "lab", "id": "7"},
            "source": {"kind": "webrtc_in", "diagnostic": True},
            "profile": "DIAGNOSTIC", "provider": "simulated"})
        assert code3 == 400
        assert err["error"]["code"] == "CONFIG_INVALID"
        assert "unknown_source_kind" in err["error"]["message"]
        # kind resuelto no soportado por el resolver: error explicito.
        code4, err4 = h.call("POST", "/v1/leases", {
            "camera": {"source": "raro", "instance": "lab", "id": "7"},
            "source": {}, "profile": "DIAGNOSTIC", "provider": "simulated"})
        assert code4 == 400 and "unknown_source_kind" in err4["error"]["message"]
        # kind pedido distinto del resuelto: sin coercion silenciosa.
        code5, err5 = h.call("POST", "/v1/leases", {
            "camera": {"source": "lab", "instance": "lab", "id": "7"},
            "source": {"kind": "mjpeg_http"},
            "profile": "DIAGNOSTIC", "provider": "simulated"})
        assert code5 == 400 and "source_kind_mismatch" in err5["error"]["message"]
        # El cliente no puede dictar URL arbitraria: sin instancia configurada
        # falla aunque envie source.url.
        code6, err6 = h.call("POST", "/v1/leases", {
            "camera": {"source": "no-config", "instance": "x", "id": "7"},
            "source": {"url": "http://127.0.0.1:9/evil"},
            "profile": "DIAGNOSTIC", "provider": "simulated"})
        assert code6 == 400
    finally:
        h.stop()
        snap_srv.shutdown()
        snap_srv.server_close()
