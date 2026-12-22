"""Utilidades de pruebas: servicio autonomo in-process + datos sinteticos.

Arranca un ``SessionManager`` real (API loopback + TransportServer JVR1) en un
puerto efimero para probar LabUI como cliente sin depender de systemd ni de la
red externa. Solo usa fuente sintetica y proveedor simulado (diagnostico).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.request

from josvision_runtime.cameras import CameraResolver
from josvision_runtime.manager import SessionManager
from josvision_runtime.transport import decode_message

SYNTHETIC_BODY = {
    "camera": {"source": "lab", "instance": "lab", "id": "7", "name": "Cam"},
    "source": {"kind": "synthetic", "fps": 30, "diagnostic": True},
    "profile": "DIAGNOSTIC", "provider": "simulated",
}


def lifetime_body(**overrides):
    body = json.loads(json.dumps(SYNTHETIC_BODY))
    body.update(overrides)
    return body


class ServiceHarness:
    """SessionManager + ThreadingHTTPServer en puerto efimero."""

    def __init__(self, *, lease_ttl_s=6.0, lease_heartbeat_interval_s=2.0,
                 lease_grace_s=0.0, clock_s=None, start_reaper=False,
                 resolver=None, model_path=None, revision="rev-test"):
        self.clock = clock_s
        self.manager = SessionManager(
            model_path=model_path, revision=revision,
            resolver=resolver or CameraResolver({}),
            lease_ttl_s=lease_ttl_s,
            lease_heartbeat_interval_s=lease_heartbeat_interval_s,
            lease_grace_s=lease_grace_s,
            clock_s=clock_s,
            start_reaper=start_reaper)
        self.httpd = self.manager.make_http("127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def call(self, method, path, body=None, timeout=5.0):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw.decode("utf-8")) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                payload = {}
            return exc.code, payload

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.manager.stop_all()
        except Exception:  # noqa: BLE001
            pass


class WSClient:
    """Cliente WebSocket minimo para pruebas JVR1."""

    def __init__(self, port, path, timeout=3.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            data += chunk
        self.handshake = data.split(b"\r\n", 1)[0].decode("latin-1")
        self.ok = "101" in self.handshake
        self._buf = bytearray()

    def send_text(self, text):
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        else:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_frame(self, timeout=1.0):
        self.sock.settimeout(timeout)
        try:
            while True:
                if len(self._buf) >= 2:
                    b0, b1 = self._buf[0], self._buf[1]
                    opcode = b0 & 0x0F
                    length = b1 & 0x7F
                    offset = 2
                    if length == 126:
                        if len(self._buf) < 4:
                            raise ValueError("short")
                        length = struct.unpack_from(">H", self._buf, 2)[0]
                        offset = 4
                    elif length == 127:
                        if len(self._buf) < 10:
                            raise ValueError("short")
                        length = struct.unpack_from(">Q", self._buf, 2)[0]
                        offset = 10
                    if len(self._buf) >= offset + length:
                        payload = bytes(self._buf[offset:offset + length])
                        del self._buf[:offset + length]
                        return opcode, payload
                chunk = self.sock.recv(65536)
                if not chunk:
                    return None
                self._buf += chunk
        except (socket.timeout, TimeoutError, ConnectionResetError, OSError):
            return None

    def recv_message(self, timeout=1.0):
        frame = self.recv_frame(timeout)
        if frame is None:
            return None
        opcode, payload = frame
        if opcode == 0x2:
            meta, body = decode_message(payload)
            return ("binary", meta, body)
        if opcode == 0x1:
            return ("text", json.loads(payload.decode("utf-8")))
        if opcode == 0x8:
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
            return ("close", code)
        return ("other", opcode, payload)

    def recv_frame_message(self, timeout=2.0):
        """Primer mensaje binario de tipo 'frame' (ignora diagnostics)."""
        end = time.time() + timeout
        while time.time() < end:
            msg = self.recv_message(timeout=max(0.05, end - time.time()))
            if msg is None:
                return None
            if msg[0] == "binary" and msg[1].get("type") == "frame":
                return msg
        return None

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
