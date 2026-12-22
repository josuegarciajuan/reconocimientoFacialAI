"""LabUI como cliente/proxy del servicio autonomo (leases + WebSocket JVR1).

Verifica la ruta desplegada sin systemd: un ``SessionManager`` real in-process
expone la API loopback y TransportServer; ``LabUiServer`` solo consume leases y
proxia el WebSocket hacia el puerto autorizado por el servicio.
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from josvision_lab.labui.server import LabUiServer
from runtime_harness import ServiceHarness, WSClient, lifetime_body

CAM = {"source": "lab", "instance": "lab", "id": "7", "name": "Cam"}


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post(url, obj):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _delete(url):
    req = urllib.request.Request(url, method="DELETE")
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post_error(url, obj):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(url, obj)
    return exc.value.code, json.loads(exc.value.read().decode("utf-8"))["error"]["code"]


def _labui(tmp_path, harness):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None,
                      realtime_enabled=True, runtime_url=harness.url)
    srv.start()
    return srv


def _ws_via_labui(srv, session):
    t = session["transport"]
    q = urllib.parse.urlencode({"channel": t["channel"], "mode": "video",
                                "lease_id": t.get("lease_id", session["lease_id"]),
                                "runtime_id": t.get("runtime_id", session.get("runtime_id")),
                                "token": t["ticket"]})
    return WSClient(srv.port, "/rf/lab/ws?" + q)


def _create_labui(srv, **over):
    body = {"camera": CAM,
            "source": {"kind": "synthetic", "fps": 30, "diagnostic": True},
            "profile": "DIAGNOSTIC", "provider": "simulated"}
    body.update(over)
    return _post(srv.url + "/api/realtime/sessions", body)[1]["session"]


def _rss_kb():
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            return int(fh.read().split()[1]) * 4
    except Exception:  # noqa: BLE001
        return 0


# --------------------------------------------------------------------------
# API de LabUI -> leases del servicio autonomo
# --------------------------------------------------------------------------
def test_labui_session_routes_use_lease_api_and_heartbeat(tmp_path):
    h = ServiceHarness(lease_grace_s=0)
    srv = _labui(tmp_path, h)
    try:
        s = _create_labui(srv)
        assert s["lease_id"] == s["session_id"]
        assert s["runtime_id"]
        assert s["transport"]["ws_path"] == "/rf/lab/ws"
        assert "port" not in s["transport"]
        # La sesion creada desde LabUI aparece realmente en rf-josvision-runtime.
        status = h.call("GET", "/status")[1]
        assert len(status["runtimes"]) == 1
        assert status["leases"][0]["lease_id"] == s["lease_id"]
        # Heartbeat y ticket se proxian al servicio.
        code, hb = _post(srv.url + f"/api/realtime/sessions/{s['lease_id']}/heartbeat", {})
        assert code == 200 and hb["lease"]["expires_at_s"]
        code, tk = _post(srv.url + f"/api/realtime/sessions/{s['lease_id']}/ticket", {})
        assert code == 200 and tk["transport"]["ticket"]
        # Estado de LabUI refleja la lease del servicio.
        _, rt_status = _get(srv.url + "/api/realtime/status")
        assert rt_status["realtime"]["enabled"] is True
        assert rt_status["realtime"]["runtime_available"] is True
        assert len(rt_status["realtime"]["sessions"]) == 1
        # Cierre: libera la lease y el runtime se recolecta (ultima lease).
        assert _delete(srv.url + f"/api/realtime/sessions/{s['lease_id']}")[0] == 200
        assert h.call("GET", "/status")[1]["runtimes"] == []
    finally:
        srv.stop()
        h.stop()


def test_labui_ws_proxy_two_consumers_and_isolated_close(tmp_path):
    h = ServiceHarness(lease_grace_s=0)
    srv = _labui(tmp_path, h)
    try:
        a = _create_labui(srv)
        b = _create_labui(srv)
        assert a["runtime_id"] == b["runtime_id"]
        assert a["lease_id"] != b["lease_id"]
        # Ambas leases aparecen en rf-josvision-runtime.
        leases = {l["lease_id"] for l in h.call("GET", "/v1/leases")[1]["leases"]}
        assert {a["lease_id"], b["lease_id"]} <= leases
        old_a_path = None
        ws_a = _ws_via_labui(srv, a)
        ws_b = _ws_via_labui(srv, b)
        try:
            assert ws_a.ok and ws_b.ok, (ws_a.handshake, ws_b.handshake)
            fa = ws_a.recv_frame_message(timeout=5.0)
            fb = ws_b.recv_frame_message(timeout=5.0)
            assert fa is not None and fb is not None
            assert fa[1]["frame"]["frame_id"] and fa[1]["pose"]
            # Cerrar la lease A (via DELETE) no interrumpe a B.
            t = a["transport"]
            old_a_path = "/rf/lab/ws?" + urllib.parse.urlencode({
                "channel": t["channel"], "mode": "video",
                "lease_id": a["lease_id"], "runtime_id": a["runtime_id"],
                "token": t["ticket"]})
            _delete(srv.url + f"/api/realtime/sessions/{a['lease_id']}")
            ws_a.close()
            seq_b0 = fb[1]["frame"]["seq"]
            got = False
            end = time.time() + 2.5
            while time.time() < end:
                m = ws_b.recv_frame_message(timeout=1.0)
                if m and m[1]["frame"]["seq"] > seq_b0:
                    got = True
                    break
            assert got, "B dejo de recibir JVR1 tras cerrar la lease A"
            # A no puede reconectar a traves del proxy con su ticket anterior.
            ws_a2 = WSClient(srv.port, old_a_path)
            assert ws_a2.ok is False, "el proxy acepto reconectar una lease liberada"
            assert "403" in ws_a2.handshake
            ws_a2.close()
            # Solo la lease B sigue activa en el runtime.
            leases = {l["lease_id"] for l in h.call("GET", "/v1/leases")[1]["leases"]}
            assert leases == {b["lease_id"]}
            assert len(h.call("GET", "/status")[1]["runtimes"]) == 1
            # B es la ultima lease: cerrarla cierra el runtime y las leases.
            _delete(srv.url + f"/api/realtime/sessions/{b['lease_id']}")
            status = h.call("GET", "/status")[1]
            assert status["leases"] == [] and status["runtimes"] == []
        finally:
            ws_a.close()
            ws_b.close()
    finally:
        srv.stop()
        h.stop()


def test_labui_expired_lease_does_not_cut_other_and_cannot_reconnect(tmp_path):
    class FakeClock:
        def __init__(self):
            self.t = 7000.0

        def __call__(self):
            return self.t

        def advance(self, dt):
            self.t += float(dt)

    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_heartbeat_interval_s=2.0,
                       lease_grace_s=0.0, clock_s=clock, start_reaper=False)
    srv = _labui(tmp_path, h)
    try:
        a = _create_labui(srv)
        b = _create_labui(srv)
        t = a["transport"]
        old_a_path = "/rf/lab/ws?" + urllib.parse.urlencode({
            "channel": t["channel"], "mode": "video",
            "lease_id": a["lease_id"], "runtime_id": a["runtime_id"],
            "token": t["ticket"]})
        ws_a = _ws_via_labui(srv, a)
        ws_b = _ws_via_labui(srv, b)
        try:
            assert ws_a.ok and ws_b.ok
            assert ws_a.recv_frame_message(timeout=5.0) is not None
            fb = ws_b.recv_frame_message(timeout=5.0)
            assert fb is not None
            # Renovar B y dejar expirar A sin llamar al reaper.
            clock.advance(4.0)
            assert _post(srv.url + f"/api/realtime/sessions/{b['lease_id']}/heartbeat",
                         {})[0] == 200
            clock.advance(3.0)
            # El proxy rechaza reconectar A aunque B siga activa en el mismo canal.
            ws_a2 = WSClient(srv.port, old_a_path)
            assert ws_a2.ok is False and "403" in ws_a2.handshake
            ws_a2.close()
            assert _post_error(
                srv.url + f"/api/realtime/sessions/{a['lease_id']}/heartbeat",
                {})[0] == 404
            assert _post_error(
                srv.url + f"/api/realtime/sessions/{a['lease_id']}/ticket",
                {})[0] == 404
            seq_b0 = fb[1]["frame"]["seq"]
            got = False
            end = time.time() + 2.5
            while time.time() < end:
                m = ws_b.recv_frame_message(timeout=1.0)
                if m and m[1]["frame"]["seq"] > seq_b0:
                    got = True
                    break
            assert got, "B dejo de recibir al expirar la lease A"
        finally:
            ws_a.close()
            ws_b.close()
    finally:
        srv.stop()
        h.stop()


def test_labui_ws_proxy_rejects_unknown_channel(tmp_path):
    h = ServiceHarness(lease_grace_s=0)
    srv = _labui(tmp_path, h)
    try:
        ws = WSClient(srv.port, "/rf/lab/ws?channel=no-existe&mode=video&token=x")
        try:
            assert ws.ok is False, "el proxy no debe aceptar canales sin lease vigente"
            assert "403" in ws.handshake or "101" not in ws.handshake
        finally:
            ws.close()
    finally:
        srv.stop()
        h.stop()


def test_labui_expired_lease_returns_404_and_recreates(tmp_path):
    class FakeClock:
        def __init__(self):
            self.t = 9000.0

        def __call__(self):
            return self.t

        def advance(self, dt):
            self.t += float(dt)

    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_grace_s=0.0, clock_s=clock)
    srv = _labui(tmp_path, h)
    try:
        a = _create_labui(srv)
        clock.advance(10.0)
        h.manager._leases.sweep()
        code, err = _post_error(
            srv.url + f"/api/realtime/sessions/{a['lease_id']}/heartbeat", {})
        assert code == 404 and err == "LEASE_EXPIRED"
        assert h.call("GET", "/status")[1]["runtimes"] == []
        # Recrear para la misma camara produce una lease/runtime nuevos y sanos.
        b = _create_labui(srv)
        assert b["lease_id"] != a["lease_id"]
        assert b["runtime_id"] != a["runtime_id"]
        assert _post(srv.url + f"/api/realtime/sessions/{b['lease_id']}/heartbeat", {})[0] == 200
    finally:
        srv.stop()
        h.stop()


# --------------------------------------------------------------------------
# 7. Veinte ciclos crear/conectar/cerrar sin fugas
# --------------------------------------------------------------------------
def test_twenty_cycles_create_connect_close_no_leaks(tmp_path):
    """20 ciclos crear/conectar/cerrar sobre la ruta LabUI->runtime.

    Medicion:
      * hilos: ``threading.active_count()`` antes del primer ciclo y tras
        asentar 0.5 s del ultimo cierre (el proceso contiene el servidor HTTP de
        LabUI, el HTTP del manager y el accept-loop del transporte, todos
        persistentes). Se exige que el delta de hilos sea pequeno (<=4).
      * RSS: ``/proc/self/statm`` (paginas * 4096) antes y al final; se exige
        que no crezca de forma sostenida (delta < 100 MB tras 20 ciclos).
      * recursos: 0 leases y 0 runtimes en el servicio al terminar.
    """
    h = ServiceHarness(lease_grace_s=0)
    srv = _labui(tmp_path, h)
    cycles = 20
    try:
        # Un ciclo de calentamiento para que se estabilicen hilos persistentes.
        warm = _create_labui(srv)
        ws = _ws_via_labui(srv, warm)
        assert ws.ok
        ws.recv_frame_message(timeout=5.0)
        ws.close()
        _delete(srv.url + f"/api/realtime/sessions/{warm['lease_id']}")
        time.sleep(0.6)
        threads_before = threading.active_count()
        rss_before = _rss_kb()
        body_small = {"camera": CAM,
                      "source": {"kind": "synthetic", "fps": 30, "diagnostic": True,
                                 "width": 64, "height": 48},
                      "profile": "DIAGNOSTIC", "provider": "simulated"}
        for _ in range(cycles):
            s = _post(srv.url + "/api/realtime/sessions", body_small)[1]["session"]
            ws = _ws_via_labui(srv, s)
            assert ws.ok, ws.handshake
            msg = ws.recv_frame_message(timeout=5.0)
            assert msg is not None
            ws.close()
            _delete(srv.url + f"/api/realtime/sessions/{s['lease_id']}")
        time.sleep(0.8)
        status = h.call("GET", "/status")[1]
        assert status["leases"] == []
        assert status["runtimes"] == []
        lab_status = _get(srv.url + "/api/realtime/status")[1]["realtime"]
        assert lab_status["sessions"] == []
        threads_after = threading.active_count()
        rss_after = _rss_kb()
        assert threads_after - threads_before <= 4, (
            f"crecimiento de hilos: {threads_before} -> {threads_after}")
        assert (rss_after - rss_before) < 100 * 1024, (
            f"crecimiento de RSS: {rss_before} -> {rss_after} KB")
    finally:
        srv.stop()
        h.stop()
