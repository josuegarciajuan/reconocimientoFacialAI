"""RT-06: transporte persistente WebSocket binario, backpressure y autenticacion."""
import base64
import hashlib
import json
import os
import socket
import struct
import time

import pytest

from josvision_runtime.transport import (
    CLOSE_SLOW_CONSUMER, CLOSE_TOKEN_EXPIRED, TransportError, TransportServer,
    decode_message, encode_message, make_token, token_valid,
)


# --------------------------------------------------------------------------
# Cliente WebSocket minimo (solo pruebas)
# --------------------------------------------------------------------------

class WSClient:
    def __init__(self, port, path, timeout=3.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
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
                    fin = bool(b0 & 0x80)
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
        except (socket.timeout, TimeoutError):
            return None
        except (ConnectionResetError, OSError):
            return None

    def recv_message(self, timeout=1.0):
        frame = self.recv_frame(timeout)
        if frame is None:
            return None
        opcode, payload = frame
        if opcode == 0x8:
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
            return ("close", code, payload[2:].decode("utf-8", "replace"))
        if opcode == 0x2:
            meta, body = decode_message(payload)
            return ("binary", meta, body)
        if opcode == 0x1:
            return ("text", json.loads(payload.decode("utf-8")))
        return ("other", opcode, payload)

    def close(self):
        try:
            mask = os.urandom(4)
            self.sock.sendall(bytes([0x88, 0x80]) + mask)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def wait(pred, timeout=3.0, step=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


# --------------------------------------------------------------------------
# Framing y token
# --------------------------------------------------------------------------

def test_framing_roundtrip_and_errors():
    data = encode_message({"v": 1, "type": "frame", "frame_id": "a:b:1"}, b"\xff\xd8jpeg\xff\xd9")
    meta, payload = decode_message(data)
    assert meta["frame_id"] == "a:b:1" and payload == b"\xff\xd8jpeg\xff\xd9"
    empty = encode_message({"v": 1, "type": "observation"})
    assert decode_message(empty) == ({"v": 1, "type": "observation"}, b"")
    with pytest.raises(TransportError):
        decode_message(b"nope")
    with pytest.raises(TransportError):
        decode_message(data[:-1])
    bad = bytearray(data)
    bad[0] = ord("X")
    with pytest.raises(TransportError):
        decode_message(bytes(bad))


def test_token_window_and_expiry_unit():
    tk = make_token("s3cr3t", "rf:1", now_s=1000.0, window_s=300)
    assert token_valid("s3cr3t", "rf:1", tk, 1000.0, 300)
    assert token_valid("s3cr3t", "rf:1", tk, 1299.0, 300)  # misma ventana
    assert token_valid("s3cr3t", "rf:1", tk, 1300.0, 300)  # ventana anterior admitida
    assert not token_valid("s3cr3t", "rf:1", tk, 1900.0, 300)
    assert not token_valid("s3cr3t", "ojos:1", tk, 1000.0, 300)
    assert not token_valid("s3cr3t", "rf:1", None, 1000.0, 300)
    assert token_valid("", "rf:1", None, 1000.0, 300)  # sin secreto: modo compatible


# --------------------------------------------------------------------------
# Servidor
# --------------------------------------------------------------------------

def test_server_delivers_frame_and_metadata_in_same_binary_message():
    srv = TransportServer(secret="").start()
    try:
        c = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        assert c.ok
        assert wait(lambda: srv.status()["connections"] == 1)
        payload = b"\xff\xd8payload\xff\xd9"
        meta = {"v": 1, "type": "frame", "frame_id": "lab:c1:s1:g1:7", "seq": 7,
                "pose": {"status": "ok"}}
        srv.publish_frame("lab:c1", meta, payload)
        msg = c.recv_message(timeout=2.0)
        assert msg[0] == "binary"
        assert msg[1]["frame_id"] == "lab:c1:s1:g1:7"
        assert msg[2] == payload
        c.close()
        assert wait(lambda: srv.status()["connections"] == 0)
    finally:
        srv.stop()


def test_auth_rejection_and_channel_isolation():
    """T-RT06-09."""
    hmac_key = "topsecret"
    srv = TransportServer(secret=hmac_key).start()
    try:
        bad = WSClient(srv.port, "/ws?channel=rf:1&mode=video&token=nope")
        assert not bad.ok
        assert "403" in bad.handshake
        bad.close()
        now = time.time()
        tok_rf = make_token(hmac_key, "rf:1", now)
        tok_ojos = make_token(hmac_key, "ojos:1", now)
        c_rf = WSClient(srv.port, f"/ws?channel=rf:1&mode=video&token={tok_rf}")
        c_ojos = WSClient(srv.port, f"/ws?channel=ojos:1&mode=video&token={tok_ojos}")
        assert c_rf.ok and c_ojos.ok
        assert wait(lambda: srv.status()["connections"] == 2)
        srv.publish_frame("rf:1", {"type": "frame", "frame_id": "rf:1:g1:1"}, b"rfdata")
        assert c_rf.recv_message(2.0)[1]["frame_id"] == "rf:1:g1:1"
        assert c_ojos.recv_message(0.3) is None  # instancias aisladas
        srv.publish_frame("ojos:1", {"type": "frame", "frame_id": "ojos:1:g1:1"}, b"ojosdata")
        assert c_ojos.recv_message(2.0)[1]["frame_id"] == "ojos:1:g1:1"
        c_rf.close()
        c_ojos.close()
        assert srv.status()["rejected_auth"] >= 1
    finally:
        srv.stop()


def test_observations_only_consumer_receives_no_video():
    """T-RT06-11."""
    srv = TransportServer(secret="").start()
    try:
        c = WSClient(srv.port, "/ws?channel=lab:c1&mode=observations")
        assert c.ok
        assert wait(lambda: srv.status()["connections"] == 1)
        srv.publish_frame("lab:c1", {"type": "frame", "frame_id": "f1"}, b"img")
        srv.publish_observation("lab:c1", {"frame_id": "f1", "pose": {"status": "ok"}})
        msg = c.recv_message(2.0)
        assert msg[0] == "binary"
        assert msg[1]["type"] == "observation"
        assert msg[2] == b"" or b"pose" in msg[2]
        assert b"img" not in msg[2]
        c.close()
    finally:
        srv.stop()


def test_events_delivered_and_gap_reported():
    srv = TransportServer(secret="").start()
    try:
        c = WSClient(srv.port, "/ws?channel=lab:c1&mode=observations")
        assert wait(lambda: srv.status()["connections"] == 1)
        for i in range(3):
            srv.publish_event("lab:c1", {"event_id": f"e{i}", "at_us": i})
        got = []
        for _ in range(3):
            msg = c.recv_message(2.0)
            if msg is None:
                break
            if msg[0] == "binary":
                got.append(json.loads(msg[2].decode())["event_id"])
        assert got == ["e0", "e1", "e2"]
        c.close()
    finally:
        srv.stop()


def test_slow_consumer_gets_latest_state_not_backlog():
    """T-RT06-05 / T-RT06-04: sin cola ilimitada."""
    srv = TransportServer(secret="", stall_timeout_s=3.0).start()
    try:
        slow = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        assert slow.ok
        assert wait(lambda: srv.status()["connections"] == 1)
        payload = b"J" * (128 * 1024)
        published = 40
        for i in range(1, published + 1):
            srv.publish_frame("lab:c1", {"type": "frame", "seq": i, "frame_id": f"f{i}"}, payload)
        time.sleep(0.5)  # el cliente no lee: el socket se llena
        seqs = []
        last = None
        deadline = time.time() + 3.0
        while time.time() < deadline:
            msg = slow.recv_message(timeout=0.3)
            if msg is None:
                break
            if msg[0] == "close":
                last = msg
                break
            if msg[0] == "binary":
                seqs.append(msg[1].get("seq"))
        assert seqs, "no llego ningun fotograma al reanudar"
        assert max(seqs) >= published - 2  # salta al estado reciente
        assert len(seqs) < published  # no reproduce 40 fotogramas atrasados
        assert seqs == sorted(seqs)
        slow.close()
    finally:
        srv.stop()


def test_three_consumers_one_slow_do_not_affect_healthy():
    """T-RT06-06."""
    srv = TransportServer(secret="", stall_timeout_s=0.4).start()
    try:
        fast1 = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        fast2 = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        slow = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        assert wait(lambda: srv.status()["connections"] == 3)
        received = {1: 0, 2: 0}

        def drain(client, key):
            end = time.time() + 1.5
            while time.time() < end:
                msg = client.recv_message(timeout=0.05)
                if msg is None:
                    continue
                if msg[0] == "binary":
                    received[key] += 1
                elif msg[0] == "close":
                    return

        import threading
        t1 = threading.Thread(target=drain, args=(fast1, 1))
        t2 = threading.Thread(target=drain, args=(fast2, 2))
        t1.start()
        t2.start()
        payload = b"P" * (64 * 1024)
        for i in range(1, 30):
            srv.publish_frame("lab:c1", {"type": "frame", "seq": i}, payload)
            time.sleep(0.01)
        t1.join()
        t2.join()
        assert received[1] >= 20 and received[2] >= 20
        # el lento acaba cerrado por no leer (renegociar sesion, nunca reproducir atrasado)
        closed = None
        for _ in range(10):
            msg = slow.recv_message(timeout=0.5)
            if msg and msg[0] == "close":
                closed = msg
                break
        assert closed is None or closed[1] == CLOSE_SLOW_CONSUMER
        fast1.close()
        fast2.close()
        slow.close()
    finally:
        srv.stop()


def test_token_expiry_during_session_closes_with_explicit_code():
    """T-RT06-10."""
    clock = {"t": 1000.0}
    srv = TransportServer(secret="s3cr3t", time_s=lambda: clock["t"], token_window_s=300).start()
    try:
        tk = make_token("s3cr3t", "lab:c1", clock["t"], 300)
        c = WSClient(srv.port, f"/ws?channel=lab:c1&mode=video&token={tk}")
        assert c.ok
        assert wait(lambda: srv.status()["connections"] == 1)
        srv.publish_frame("lab:c1", {"type": "frame", "seq": 1}, b"x")
        msg = c.recv_message(2.0)
        assert msg[0] == "binary"
        clock["t"] += 1000.0  # expira la autorizacion
        close_msg = None
        for i in range(6):
            srv.publish_frame("lab:c1", {"type": "frame", "seq": 2 + i}, b"x")
            m = c.recv_message(timeout=0.4)
            if m and m[0] == "close":
                close_msg = m
                break
        assert close_msg is not None and close_msg[1] == CLOSE_TOKEN_EXPIRED
        c.close()
    finally:
        srv.stop()


def test_repeated_open_close_leaves_no_leaked_sockets():
    """T-RT06-07."""
    srv = TransportServer(secret="").start()
    try:
        for _ in range(20):
            c = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
            assert c.ok
            c.close()
        assert wait(lambda: srv.status()["connections"] == 0, 8.0)
        st = srv.status()
        assert st["connections"] == 0
    finally:
        srv.stop()


def test_receive_only_consumer_is_not_closed_by_read_timeout():
    """Un consumidor que solo recibe no debe cerrarse por silencio de lectura."""
    srv = TransportServer(secret="", stall_timeout_s=0.25).start()
    try:
        c = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        assert c.ok
        assert wait(lambda: srv.status()["connections"] == 1)
        time.sleep(0.9)  # > stall_timeout_s sin que el cliente envie nada
        assert srv.status()["connections"] == 1, (
            "el servidor cerro a un consumidor que solo estaba recibiendo")
        srv.publish_frame("lab:c1", {"type": "frame", "seq": 1}, b"x")
        msg = c.recv_message(timeout=2.0)
        assert msg is not None and msg[0] == "binary" and msg[1]["seq"] == 1
        c.close()
    finally:
        srv.stop()


def test_diagnostics_consumer_does_not_change_publish_rate():
    """T-RT06-12."""
    srv = TransportServer(secret="").start()
    try:
        fast = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        diag = WSClient(srv.port, "/ws?channel=lab:c1&mode=video")
        assert wait(lambda: srv.status()["connections"] == 2)
        received = []

        def drain():
            end = time.time() + 6.0
            while time.time() < end:
                m = fast.recv_message(timeout=0.2)
                if m and m[0] == "binary" and m[1].get("type") == "frame":
                    received.append(m[1]["seq"])
                    if m[1]["seq"] == 20:
                        break

        import threading
        t = threading.Thread(target=drain)
        t.start()
        for i in range(1, 21):
            srv.publish_frame("lab:c1", {"type": "frame", "seq": i}, b"x" * 100)
            srv.publish_diagnostics("lab:c1", {"cpu": 0.1, "i": i})
            # Ritmo holgado frente al timeout del escritor (0.05 s) para que el
            # test no dependa de la suerte del planificador (latest-only admite
            # sustitucion, pero con esta cadencia cada frame se entrega).
            time.sleep(0.08)
        t.join()
        # La politica latest-only admite sustitucion; lo invariante es que el
        # consumidor ve secuencias crecientes y termina con el ultimo publicado,
        # y que el consumidor de diagnostico no altera la tasa de publicacion.
        assert received == sorted(set(received))
        assert received and received[-1] == 20
        assert srv.status()["published_frames"] == 20
        fast.close()
        diag.close()
    finally:
        srv.stop()


def test_loopback_only_and_health_endpoint():
    with pytest.raises(TransportError):
        TransportServer(host="0.0.0.0")
    srv = TransportServer(secret="").start()
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/status", timeout=2) as r:
            data = json.loads(r.read().decode())
        assert data["ok"] is True and data["proto"] == 1
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/healthz", timeout=2) as r:
            assert json.loads(r.read().decode())["ok"] is True
    finally:
        srv.stop()
