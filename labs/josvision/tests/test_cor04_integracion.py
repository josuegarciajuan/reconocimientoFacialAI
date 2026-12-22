"""COR-04: integracion real de LAT-01 con el runtime por WebSocket JVR1 (T-COR04-*).

Pruebas de extremo a extremo del servidor de laboratorio:
* la sesion se crea por IDENTIDAD de camara (el servidor resuelve la URL),
* el consumidor recibe mensajes binarios JVR1 con imagen + postura del MISMO
  fotograma (meta.frame.seq == meta del mismo mensaje),
* las confirmaciones de presentacion se registran en el servidor,
* dos consumidores comparten UNA captura/inferencia,
* un proveedor real pedido y no disponible es error explicito (sin fallback),
* una fuente detenida no aparece como vigente.
"""
import base64
import hashlib
import hmac
import io
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)

from josvision_lab.labui.server import LabUiServer  # noqa: E402


class MjpegServer:
    def __init__(self, color=(200, 30, 30), fps=30.0):
        import http.server
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), color).save(buf, format="JPEG", quality=60)
        self.frame = buf.getvalue()
        self.fps = fps
        self._stop = threading.Event()
        self._seen = []
        ref = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                ref._seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    while not ref._stop.is_set():
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(ref.frame)).encode() + b"\r\n\r\n"
                                         + ref.frame + b"\r\n")
                        self.wfile.flush()
                        time.sleep(1.0 / ref.fps)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                self.close_connection = True

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:  # noqa: BLE001
            pass


class WsClient:
    """Cliente WebSocket minimo que decodifica JVR1 y envia confirmaciones."""

    def __init__(self, port, path):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.sock.recv(4096)
        self.handshake = data.split(b"\r\n", 1)[0]
        self.frames = []
        self.closed = False
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self):
        buf = bytearray()
        self.sock.settimeout(0.3)
        while not self._stop.is_set():
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 2:
                ln = buf[1] & 0x7F
                off = 2
                if ln == 126:
                    if len(buf) < 4:
                        break
                    ln = struct.unpack_from(">H", buf, 2)[0]
                    off = 4
                elif ln == 127:
                    if len(buf) < 10:
                        break
                    ln = struct.unpack_from(">Q", buf, 2)[0]
                    off = 10
                if len(buf) < off + ln:
                    break
                op = buf[0] & 0x0F
                payload = bytes(buf[off:off + ln])
                del buf[:off + ln]
                if op == 0x2:
                    self.frames.append(payload)
                elif op == 0x8:
                    self.closed = True
                    return

    def send_text(self, text: str):
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(0x80 | len(payload))
        else:
            header.append(0x80 | 126)
            header += struct.pack(">H", len(payload))
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def parse_jvr1(payload: bytes):
    assert payload[:4] == b"JVR1"
    meta_len, payload_len = struct.unpack_from(">II", payload, 4)
    meta = json.loads(payload[12:12 + meta_len].decode("utf-8"))
    data = payload[12 + meta_len:12 + meta_len + payload_len]
    return meta, data


def _post(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _delete(url):
    req = urllib.request.Request(url, method="DELETE")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


@pytest.fixture()
def lab_env(tmp_path, monkeypatch):
    from runtime_harness import ServiceHarness
    from josvision_runtime.cameras import CameraResolver
    mjpeg = MjpegServer()
    monkeypatch.setenv("JOSVISION_CAMERA_SOURCES", json.dumps({
        "ojos": {"live_base": f"http://127.0.0.1:{mjpeg.port}", "instances": ["ojos"],
                 "cameras": [1]},
        "rf": {"live_base": "http://127.0.0.1:9", "instances": ["laboral"], "cameras": [1]},
    }))
    # Servicio autonomo real (propietario del motor) + LabUI como cliente/proxy.
    harness = ServiceHarness(
        resolver=CameraResolver.from_env(), model_path="/nonexistent/model.task",
        lease_grace_s=0.0, revision="rev-cor04")
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=REPO,
                      realtime_enabled=True, mediapipe_model="/nonexistent/model.task",
                      runtime_url=harness.url)
    srv.start()
    try:
        yield srv, mjpeg
    finally:
        srv.stop()
        harness.stop()
        mjpeg.stop()


def _camera():
    return {"source": "ojos", "instance": "ojos", "id": "1", "name": "Webcam"}


def test_jvr1_session_end_to_end_with_identity_resolution(lab_env):
    """T-COR04-02/03/06/14 y T-COR04-16 parcial: sesion real + JVR1 + present."""
    srv, mjpeg = lab_env
    # 1. La camara se resuelve en servidor (sin URL en la peticion)
    code, resp = _post(srv.url + "/api/realtime/sessions", {
        "camera": _camera(), "profile": "GENERAL_REALTIME", "provider": "simulated"})
    assert code == 200
    sess = resp["session"]
    sid = sess["session_id"]
    tr = sess["transport"]
    assert tr["protocol"] == "JVR1" and tr["channel"] and tr["ticket"]
    assert "url" not in json.dumps(sess.get("provider", {})).lower()
    # 2. Consumidor WebSocket binario a traves de la UI (/rf/lab/ws)
    ws = WsClient(srv.port, f"/rf/lab/ws?channel={tr['channel']}&lease_id={tr.get('lease_id', sid)}&runtime_id={tr.get('runtime_id', sess['runtime_id'])}&mode=video&token={tr['ticket']}")
    try:
        assert b"101" in ws.handshake
        deadline = time.time() + 6
        while time.time() < deadline and len(ws.frames) < 5:
            time.sleep(0.1)
        assert len(ws.frames) >= 5, "no llegaron mensajes JVR1 por el WebSocket"
        meta, data = parse_jvr1(ws.frames[-1])
        assert meta.get("type") == "frame"
        frame = meta["frame"]
        assert frame["camera_id"] == "1" and frame["scope"] == "ojos"
        # session_id del frame = runtime_id (motor compartido); sid = lease_id del consumidor.
        assert frame["session_id"] == sess["runtime_id"]
        assert sess["lease_id"] == sid and sess["runtime_id"] != sid
        assert frame.get("frame_id") and frame.get("seq") is not None
        assert frame.get("generation") is not None
        assert "t_recv_us" in frame and "t_pub_us" in meta
        assert meta["pose"]["status"] in ("ok", "degraded", "no_subject")
        assert meta["provider"]["name"] == "simulated-pose"
        assert data[:2] == b"\xff\xd8", "el payload es el JPEG del mismo fotograma"
        # 3. El navegador confirma presentacion; el servidor la registra
        for payload in ws.frames[-5:]:
            m, _ = parse_jvr1(payload)
            f = m["frame"]
            ws.send_text(json.dumps({"type": "present", "seq": f["seq"],
                                     "frame_id": f["frame_id"], "session_id": sid}))
        time.sleep(0.5)
        _, snap = _get(srv.url + f"/api/realtime/sessions/{sid}")
        assert snap["session_id"] == sid
        pres = snap["presentation"]
        assert pres["frames_presented"] >= 1
        assert pres["source"] == "browser_confirmation" and pres["physical"] is False
        assert snap["distributed_frames"] >= 5
        assert snap["camera"]["source"] == "ojos"
        assert snap["camera"]["id"] == "1"
        assert snap["source_real"] is True
        assert snap["provider"]["name"] == "simulated-pose"
        # la sesion usada para la evidencia es la MISMA que el consumidor recibio
        assert snap["metrics"]["distributed_frames"] >= 5
    finally:
        ws.close()
    _delete(srv.url + f"/api/realtime/sessions/{sid}")


def test_two_consumers_share_one_capture_and_inference(lab_env):
    """T-COR04-08 / T-COR03-14 / T-COR03-15."""
    srv, mjpeg = lab_env
    code, resp = _post(srv.url + "/api/realtime/sessions", {
        "camera": _camera(), "profile": "GENERAL_REALTIME", "provider": "simulated"})
    sid = resp["session"]["session_id"]
    tr = resp["session"]["transport"]
    sid = resp["session"]["session_id"]
    rtid = resp["session"]["runtime_id"]
    path = (f"/rf/lab/ws?channel={tr['channel']}&lease_id={tr.get('lease_id', sid)}"
            f"&runtime_id={tr.get('runtime_id', rtid)}&mode=video&token={tr['ticket']}")
    a = WsClient(srv.port, path)
    b = WsClient(srv.port, path)
    try:
        time.sleep(2.5)
        _, snap = _get(srv.url + f"/api/realtime/sessions/{sid}")
        frames = snap["counts"]["frames_published"]
        # el numero de inferencias no se duplica por tener dos consumidores
        assert snap["counts"]["frames_published"] <= snap["counts"]["frames_distributed"]
        assert len(a.frames) > 0 and len(b.frames) > 0
        # cerrar un consumidor no interrumpe al otro
        a.close()
        before = len(b.frames)
        time.sleep(1.0)
        assert len(b.frames) > before
        assert mjpeg._seen and len(mjpeg._seen) == 1, "una sola conexion a la camara"
    finally:
        a.close()
        b.close()
        _delete(srv.url + f"/api/realtime/sessions/{sid}")


def test_real_provider_unavailable_is_explicit_error(lab_env):
    """T-COR04-06 + COR-02: sin fallback silencioso al proveedor simulado."""
    srv, _ = lab_env
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(srv.url + "/api/realtime/sessions", {
            "camera": _camera(), "profile": "GENERAL_REALTIME", "provider": "auto"})
    assert exc.value.code == 503
    body = json.loads(exc.value.read().decode("utf-8"))
    assert body["error"]["code"] == "PROVIDER_UNAVAILABLE"


def test_unknown_instance_camera_rejected_explicitly(lab_env):
    srv, _ = lab_env
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(srv.url + "/api/realtime/sessions", {
            "camera": {"source": "ojos", "instance": "ojos", "id": "2", "name": "X"},
            "provider": "simulated"})
    assert exc.value.code == 400
    body = json.loads(exc.value.read().decode("utf-8"))
    assert body["error"]["code"] == "REALTIME_CONFIG_INVALID"
    assert "camera_not_in_instance" in body["error"]["message"]


def test_served_ui_has_no_browser_inference(lab_env):
    """T-COR04-01 (estatico): el HTML servido no carga MediaPipe ni /live/latest."""
    srv, _ = lab_env
    with urllib.request.urlopen(srv.url, timeout=10) as r:
        html = r.read().decode("utf-8")
    assert "new WebSocket" in html and "JVR1" in html
    assert "detectForVideo" not in html
    assert "vision_bundle.mjs" not in html
    assert "pose_landmarker_lite.task" not in html
    assert "live/latest" not in html
    assert "type:'present'" in html.replace(" ", "")


def test_runtime_status_is_honest_about_readiness(lab_env):
    srv, _ = lab_env
    _, st = _get(srv.url + "/api/realtime/status")
    rt = st["realtime"]
    assert rt["enabled"] is True
    assert rt["runtime_available"] is True
    assert rt["ready"] is False  # modelo apuntado a inexistente
    assert rt["model"]["configured"] is True and rt["model"]["present"] is False
    assert rt["provider_real_available"] is False
    assert "ojos" in [s["key"] for s in rt["camera_sources"]]
