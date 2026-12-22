"""Transporte persistente de baja latencia (WebSocket binario, solo stdlib).

Un mensaje binario lleva SIEMPRE metadatos y (si aplica) imagen en el MISMO
marco versionado, de modo que imagen y percepcion no pueden desincronizarse en
el transporte:

    "JVR1" | meta_len(4, big endian) | payload_len(4) | meta_json(utf8) | payload

Politica de backpressure por consumidor:

* Cada consumidor guarda como maximo UN fotograma pendiente (el mas reciente).
  Si el emisor produce mas rapido de lo que el socket admite, el pendiente se
  sustituye y se cuenta ``replaced``. Nunca se acumulan segundos de video.
* Un consumidor que deja de leer: el envio se bloquea como mucho
  ``stall_timeout_s``; mientras tanto la ranura sigue siendo "solo el ultimo".
  Al agotarse el plazo se cierra la conexion (renegociar sesion), nunca se
  reproduce video viejo.
* Los eventos confirmados usan un canal acotado con aviso explicito de hueco.
* Existe modo ``observations`` que NO transporta imagen.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import struct
import threading
import time
from collections import deque
from typing import Callable, Mapping, Optional

from .buffers import EventChannel
from .timing import US_PER_S

MAGIC = b"JVR1"
HEADER = struct.Struct(">4sII")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_META_BYTES = 256 * 1024
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
MAX_CLIENT_MESSAGE = 64 * 1024
TOKEN_WINDOW_S = 300
PROTOCOL_VERSION = 1

CLOSE_TOKEN_EXPIRED = 4001
CLOSE_SLOW_CONSUMER = 4002
CLOSE_BAD_REQUEST = 4003
CLOSE_LEASE_REVOKED = 4004


class TransportError(RuntimeError):
    code = "transport_error"


def encode_message(meta: Mapping, payload: bytes = b"") -> bytes:
    meta_bytes = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(meta_bytes) > MAX_META_BYTES:
        raise TransportError("metadatos demasiado grandes para un mensaje")
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise TransportError("payload demasiado grande para un mensaje")
    return HEADER.pack(MAGIC, len(meta_bytes), len(payload)) + meta_bytes + bytes(payload)


def decode_message(data: bytes) -> tuple[dict, bytes]:
    if len(data) < HEADER.size:
        raise TransportError("mensaje truncado")
    magic, meta_len, payload_len = HEADER.unpack_from(data, 0)
    if magic != MAGIC:
        raise TransportError("magic incorrecto")
    end_meta = HEADER.size + meta_len
    end_payload = end_meta + payload_len
    if len(data) != end_payload:
        raise TransportError("longitud de mensaje incoherente")
    try:
        meta = json.loads(data[HEADER.size:end_meta].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportError(f"metadatos JSON invalidos: {exc}") from exc
    if not isinstance(meta, dict):
        raise TransportError("metadatos deben ser un objeto")
    return meta, data[end_meta:end_payload]


# --------------------------------------------------------------------------
# Token HMAC con renovacion por ventana deslizante
# --------------------------------------------------------------------------

def _token_material(channel: str, lease_id: str, runtime_id: str, window: int) -> str:
    """Material firmado del ticket: canal + lease + runtime + ventana temporal.

    Vincular lease y runtime impide reutilizar un ticket valido de una lease para
    otra lease o para otra conexion, incluso compartiendo channel.
    """
    return f"rt:{channel}:{lease_id}:{runtime_id}:{window}"


def make_token(secret: str, channel: str, now_s: float, window_s: int = TOKEN_WINDOW_S,
               *, lease_id: str = "", runtime_id: str = "") -> str:
    window = int(now_s // window_s)
    material = _token_material(channel, str(lease_id or ""), str(runtime_id or ""), window)
    return hmac.new(secret.encode("utf-8"), material.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def token_valid(secret: str, channel: str, token: Optional[str], now_s: float,
                window_s: int = TOKEN_WINDOW_S, *,
                lease_id: str = "", runtime_id: str = "") -> bool:
    if not secret:
        return True
    if not token:
        return False
    window = int(now_s // window_s)
    for w in (window, window - 1):
        material = _token_material(channel, str(lease_id or ""), str(runtime_id or ""), w)
        expected = hmac.new(secret.encode("utf-8"), material.encode("utf-8"),
                            hashlib.sha256).hexdigest()
        if hmac.compare_digest(str(token), expected):
            return True
    return False


# --------------------------------------------------------------------------
# Suscriptor con backpressure latest-only
# --------------------------------------------------------------------------

class Subscriber:
    def __init__(self, *, channel: str, mode: str, conn: "Connection"):
        self.channel = channel
        self.mode = mode
        self.conn = conn
        self._cond = threading.Condition()
        self._latest_video: Optional[tuple[dict, bytes]] = None
        self._latest_observation: Optional[dict] = None
        self._latest_diagnostics: Optional[dict] = None
        self._events = EventChannel(max_events=256)
        self._stop = False
        self._replaced = 0
        self._video_sent = 0
        self._obs_sent = 0
        self._events_sent = 0
        self._bytes_sent = 0
        self._last_send_us: Optional[int] = None
        self._present_reports: deque = deque(maxlen=256)

    # -- productor -----------------------------------------------------------
    def offer_video(self, meta: dict, payload: bytes) -> None:
        with self._cond:
            if self._latest_video is not None:
                self._replaced += 1
            self._latest_video = (dict(meta), bytes(payload))
            self._cond.notify_all()

    def offer_observation(self, obs: dict) -> None:
        with self._cond:
            # El estado de observaciones es latest-state: un consumidor lento no
            # reproduce una cola de observaciones atrasadas.
            if self._latest_observation is not None and self.mode == "observations":
                self._replaced += 1
            self._latest_observation = dict(obs)
            self._cond.notify_all()

    def offer_event(self, event: dict) -> None:
        with self._cond:
            self._events.publish(event)
            self._cond.notify_all()

    def offer_diagnostics(self, diag: dict) -> None:
        with self._cond:
            self._latest_diagnostics = dict(diag)
            self._cond.notify_all()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def record_presentation(self, report: dict) -> None:
        # El servidor sella la hora de recepcion (el reloj del cliente no se usa
        # para calcular la tasa visual: solo como dato de diagnostico).
        stamped = dict(report)
        stamped["_received_s"] = time.time()
        with self._cond:
            self._present_reports.append(stamped)

    # -- consumidor ----------------------------------------------------------
    def next_batch(self, timeout_s: float = 0.05):
        """Devuelve (video, observation, events, gap, diagnostics) o None si parado."""
        with self._cond:
            if (self._latest_video is None and self._latest_observation is None
                    and not self._pending_events_locked() and self._latest_diagnostics is None
                    and not self._stop):
                self._cond.wait(timeout=timeout_s)
            if self._stop and self._latest_video is None:
                return None
            video = self._latest_video
            self._latest_video = None
            obs = self._latest_observation
            self._latest_observation = None
            diag = self._latest_diagnostics
            self._latest_diagnostics = None
            events, gap = self._events.poll(64)
            if events or gap.get("dropped"):
                self._events.recover()
            return video, obs, events, gap, diag

    def _pending_events_locked(self) -> bool:
        return self._events.pending() > 0

    def note_sent(self, nbytes: int, *, kind: str, now_us: Optional[int] = None) -> None:
        with self._cond:
            self._bytes_sent += nbytes
            self._last_send_us = now_us if now_us is not None else int(time.monotonic() * US_PER_S)
            if kind == "video":
                self._video_sent += 1
            elif kind == "observation":
                self._obs_sent += 1
            elif kind == "event":
                self._events_sent += 1

    def stats(self) -> dict:
        with self._cond:
            return {
                "channel": self.channel, "mode": self.mode,
                "video_sent": self._video_sent, "replaced": self._replaced,
                "observations_sent": self._obs_sent, "events_sent": self._events_sent,
                "bytes_sent": self._bytes_sent,
                "events_channel": self._events.stats(),
                "pending_video": self._latest_video is not None,
                "present_reports": len(self._present_reports),
            }

    def present_reports(self) -> list[dict]:
        with self._cond:
            return list(self._present_reports)


# --------------------------------------------------------------------------
# WebSocket minimo (RFC 6455) + servidor de transporte
# --------------------------------------------------------------------------

class Connection:
    def __init__(self, sock: socket.socket, peer: tuple, channel: str, mode: str,
                 token: Optional[str], server: "TransportServer", *,
                 lease_id: str = "", runtime_id: str = ""):
        self.sock = sock
        self.peer = peer
        self.channel = channel
        self.mode = mode
        self.token = token
        self.lease_id = str(lease_id or "")
        self.runtime_id = str(runtime_id or "")
        self.server = server
        self.subscriber = Subscriber(channel=channel, mode=mode, conn=self)
        self._stop = threading.Event()
        self._send_lock = threading.Lock()
        self._closed = False
        self._close_code: Optional[int] = None
        self._close_reason = ""
        self.sent_messages = 0
        self.sent_bytes = 0

    # -- envio ---------------------------------------------------------------
    def send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        with self._send_lock:
            if self._closed:
                raise TransportError("conexion cerrada")
            self.sock.sendall(bytes(header) + payload)
            self.sent_messages += 1
            self.sent_bytes += n + len(header)

    def send_message(self, meta: dict, payload: bytes = b"", *, kind: str = "video") -> None:
        data = encode_message(meta, payload)
        self.send_frame(0x2, data)
        self.subscriber.note_sent(len(data), kind=kind, now_us=self.server.now_us())

    def send_json(self, obj: dict) -> None:
        self.send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._close_code = code
        self._close_reason = reason
        try:
            self.send_frame(0x8, struct.pack(">H", code) + reason.encode("utf-8")[:120])
        except Exception:  # noqa: BLE001
            pass
        self._closed = True
        self._stop.set()
        self.subscriber.stop()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass
        self.server._unregister(self)

    def token_ok(self) -> bool:
        return token_valid(self.server.secret, self.channel, self.token,
                           self.server.now_s(), self.server.token_window_s,
                           lease_id=self.lease_id, runtime_id=self.runtime_id)

    def lease_ok(self) -> bool:
        """True si la lease de esta conexion sigue vigente (comprobado sin reaper)."""
        validator = self.server.lease_validator
        if validator is None:
            return True
        try:
            return bool(validator(self.channel, self.lease_id, self.runtime_id))
        except Exception:  # noqa: BLE001
            return False

    def _authorization_ok(self) -> Optional[int]:
        """Devuelve codigo de cierre si la autorizacion ya no es valida, o None."""
        if not self.token_ok():
            return CLOSE_TOKEN_EXPIRED
        if not self.lease_ok():
            return CLOSE_LEASE_REVOKED
        return None

    # -- bucle escritor ------------------------------------------------------
    def writer_loop(self) -> None:
        stall = self.server.stall_timeout_s
        try:
            self.sock.settimeout(stall)
        except OSError:
            return
        while not self._stop.is_set():
            bad = self._authorization_ok()
            if bad is not None:
                self.close(bad, "lease_revoked" if bad == CLOSE_LEASE_REVOKED
                           else "token_expired")
                return
            batch = self.subscriber.next_batch(timeout_s=0.05)
            if batch is None:
                break
            # Revalidar justo antes de enviar: nunca entregar un fotograma a una
            # lease liberada o expirada aunque el batch ya estuviera preparado.
            bad = self._authorization_ok()
            if bad is not None:
                self.close(bad, "lease_revoked" if bad == CLOSE_LEASE_REVOKED
                           else "token_expired")
                return
            video, obs, events, gap, diag = batch
            try:
                if diag is not None and self.mode == "video":
                    self.send_message({"v": PROTOCOL_VERSION, "type": "diagnostics",
                                       "channel": self.channel}, json.dumps(diag).encode("utf-8"),
                                      kind="diagnostics")
                if video is not None and self.mode == "video":
                    meta, payload = video
                    meta = dict(meta)
                    meta.setdefault("v", PROTOCOL_VERSION)
                    meta.setdefault("type", "frame")
                    self.send_message(meta, payload, kind="video")
                if obs is not None:
                    self.send_message({"v": PROTOCOL_VERSION, "type": "observation",
                                       "channel": self.channel},
                                      json.dumps(obs, ensure_ascii=False).encode("utf-8"),
                                      kind="observation")
                if gap and gap.get("dropped"):
                    self.send_json({"v": PROTOCOL_VERSION, "type": "events_gap", "channel": self.channel,
                                    "dropped": gap.get("dropped"),
                                    "from_event_id": gap.get("from_event_id"),
                                    "recovery_required": gap.get("recovery_required")})
                for ev in events:
                    self.send_message({"v": PROTOCOL_VERSION, "type": "event",
                                       "channel": self.channel},
                                      json.dumps(ev, ensure_ascii=False).encode("utf-8"),
                                      kind="event")
            except (socket.timeout, TimeoutError):
                self.close(CLOSE_SLOW_CONSUMER, "slow_consumer")
                return
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close(1001, "peer_gone")
                return
            except TransportError:
                self.close(1011, "senderror")
                return

    # -- bucle lector --------------------------------------------------------
    def reader_loop(self) -> None:
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    chunk = self.sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    # Timeout de lectura (compartido con el plazo de envio):
                    # un consumidor que solo recibe puede estar callado mas de
                    # stall_timeout_s sin que sea un consumidor bloqueado.
                    continue
                if not chunk:
                    break
                buf += chunk
                while True:
                    consumed = self._consume_frame(buf)
                    if consumed <= 0:
                        break
                    del buf[:consumed]
        except OSError:
            pass
        finally:
            self.close(self._close_code or 1000, self._close_reason or "closed")

    def _consume_frame(self, buf: bytearray) -> int:
        if len(buf) < 2:
            return 0
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                return 0
            length = struct.unpack_from(">H", buf, 2)[0]
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                return 0
            length = struct.unpack_from(">Q", buf, 2)[0]
            offset = 10
        if length > MAX_CLIENT_MESSAGE:
            self.close(1009, "message_too_big")
            return 0
        mask = b""
        if masked:
            if len(buf) < offset + 4:
                return 0
            mask = bytes(buf[offset:offset + 4])
            offset += 4
        if len(buf) < offset + length:
            return 0
        data = bytes(buf[offset:offset + length])
        if masked:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        total = offset + length
        if not fin:
            self.close(1002, "fragmented_unsupported")
            return 0
        if opcode == 0x8:
            self.close(1000, "client_close")
            return 0
        if opcode == 0x9:
            try:
                self.send_frame(0xA, data)
            except Exception:  # noqa: BLE001
                pass
            return total
        if opcode in (0x1, 0x2):
            self._handle_client_message(data)
        return total

    def _handle_client_message(self, data: bytes) -> None:
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "present":
            self.subscriber.record_presentation(msg)
        elif msg.get("type") == "hello":
            try:
                self.send_json({"v": PROTOCOL_VERSION, "type": "hello_ack",
                                "channel": self.channel,
                                "channel_stats": self.subscriber.stats()})
            except Exception:  # noqa: BLE001
                pass


class TransportServer:
    """Servidor WebSocket de percepcion. Solo loopback por defecto."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 0, secret: str = "",
                 stall_timeout_s: float = 5.0, token_window_s: int = TOKEN_WINDOW_S,
                 clock_us: Optional[Callable[[], int]] = None,
                 time_s: Optional[Callable[[], float]] = None,
                 max_connections: int = 64,
                 health_provider: Optional[Callable[[], dict]] = None):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise TransportError("el transporte de laboratorio solo puede escuchar en loopback")
        self.host = host
        self._requested_port = int(port)
        self.secret = str(secret or "")
        self.stall_timeout_s = float(stall_timeout_s)
        self.token_window_s = int(token_window_s)
        self._clock_us = clock_us or (lambda: int(time.monotonic() * US_PER_S))
        self._time_s = time_s or time.time
        self.max_connections = int(max_connections)
        self.health_provider = health_provider
        # Validador opcional de lease vigente: ``fn(channel, lease_id, runtime_id)``.
        # Cuando esta definido, el handshake exige lease_id y comprueba la lease
        # en el momento de conectar y durante toda la conexion.
        self.lease_validator: Optional[Callable[[str, str, str], bool]] = None
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._connections: list[Connection] = []
        self._subscribers: dict[str, list[Subscriber]] = {}
        self._published_frames = 0
        self._published_observations = 0
        self._published_events = 0
        self._rejected_auth = 0
        self._started_at_s: Optional[float] = None
        self.port = port

    # -- ciclo ---------------------------------------------------------------
    def start(self) -> "TransportServer":
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self._requested_port))
        sock.listen(16)
        sock.settimeout(0.2)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._stop.clear()
        self._started_at_s = self._time_s()
        self._thread = threading.Thread(target=self._accept_loop, name="jv-ws-accept", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        for conn in list(self._connections):
            conn.close(1001, "server_stop")
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self._thread = None

    def set_lease_validator(
            self, validator: Optional[Callable[[str, str, str], bool]]) -> None:
        self.lease_validator = validator

    def revoke_lease(self, lease_id: str) -> int:
        """Cierra las conexiones WebSocket asociadas a una lease concreta.

        No afecta a otras leases del mismo channel/runtime. Devuelve cuantas
        conexiones se cerraron.
        """
        lease_id = str(lease_id or "")
        if not lease_id:
            return 0
        with self._lock:
            targets = [c for c in self._connections if c.lease_id == lease_id]
        for conn in targets:
            try:
                conn.close(CLOSE_LEASE_REVOKED, "lease_revoked")
            except Exception:  # noqa: BLE001
                pass
        return len(targets)

    def connections_for_lease(self, lease_id: str) -> int:
        lease_id = str(lease_id or "")
        with self._lock:
            return sum(1 for c in self._connections if c.lease_id == lease_id)

    def now_us(self) -> int:
        return int(self._clock_us())

    def now_s(self) -> float:
        return float(self._time_s())

    def _accept_loop(self) -> None:
        while not self._stop.is_set() and self._sock is not None:
            try:
                client, peer = self._sock.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client, peer),
                             name="jv-ws-conn", daemon=True).start()

    def _handle_client(self, client: socket.socket, peer: tuple) -> None:
        try:
            client.settimeout(10.0)
            request = self._read_http_request(client)
            if request is None:
                client.close()
                return
            method, path, headers = request
            if "websocket" not in (headers.get("upgrade") or "").lower():
                self._serve_http(client, path)
                client.close()
                return
            self._upgrade_ws(client, peer, path, headers)
        except Exception:  # noqa: BLE001
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _read_http_request(sock: socket.socket):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            data += chunk
            if len(data) > 16384:
                return None
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return None
        method, target = parts[0], parts[1]
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        return method, target, headers

    def _serve_http(self, client: socket.socket, path: str) -> None:
        route = path.split("?", 1)[0]
        status_code = 200
        if route == "/status":
            payload = self.status()
        elif route == "/healthz":
            payload = {"ok": True, "service": "josvision-runtime",
                       "uptime_s": (self.now_s() - self._started_at_s) if self._started_at_s else 0.0}
        elif route == "/readyz":
            try:
                detail = self.health_provider() if self.health_provider else {
                    "ready": False, "reason": "no_health_provider"}
            except Exception as exc:  # noqa: BLE001
                detail = {"ready": False, "reason": f"{type(exc).__name__}: {exc}"}
            payload = {"ok": bool(detail.get("ready")), **detail}
            status_code = 200 if detail.get("ready") else 503
        else:
            payload = {"ok": False, "error": "not_found"}
            status_code = 404
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = {200: "OK", 404: "Not Found", 503: "Service Unavailable"}.get(status_code, "Error")
        resp = (f"HTTP/1.1 {status_code} {reason}\r\n".encode()
                + b"Content-Type: application/json; charset=utf-8\r\nCache-Control: no-store\r\n"
                + b"Content-Length: " + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n" + body)
        try:
            client.sendall(resp)
        except OSError:
            pass

    def _upgrade_ws(self, client: socket.socket, peer: tuple, path: str, headers: dict) -> None:
        from urllib.parse import parse_qs, urlsplit
        u = urlsplit(path)
        if u.path != "/ws":
            self._serve_http(client, path)
            return
        params = parse_qs(u.query)
        channel = (params.get("channel") or [""])[0]
        mode = (params.get("mode") or ["video"])[0]
        token = (params.get("token") or [None])[0]
        lease_id = (params.get("lease_id") or [""])[0]
        runtime_id = (params.get("runtime_id") or [""])[0]
        if not channel or mode not in ("video", "observations"):
            self._reject(client, 400, "channel/mode requeridos")
            return
        if self.lease_validator is not None and not lease_id:
            with self._lock:
                self._rejected_auth += 1
            self._reject(client, 403, "lease_id requerido")
            return
        if not token_valid(self.secret, channel, token, self.now_s(), self.token_window_s,
                           lease_id=lease_id, runtime_id=runtime_id):
            with self._lock:
                self._rejected_auth += 1
            self._reject(client, 403, "token invalido")
            return
        if self.lease_validator is not None:
            try:
                lease_ok = bool(self.lease_validator(channel, lease_id, runtime_id))
            except Exception:  # noqa: BLE001
                lease_ok = False
            if not lease_ok:
                with self._lock:
                    self._rejected_auth += 1
                self._reject(client, 403, "lease inactiva")
                return
        key = headers.get("sec-websocket-key")
        if not key:
            self._reject(client, 400, "sin Sec-WebSocket-Key")
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("latin-1")).digest()).decode()
        client.sendall((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("latin-1"))
        with self._lock:
            if len(self._connections) >= self.max_connections:
                self._reject(client, 503, "demasiadas conexiones")
                return
        conn = Connection(client, peer, channel, mode, token, self,
                          lease_id=lease_id, runtime_id=runtime_id)
        with self._lock:
            self._connections.append(conn)
            self._subscribers.setdefault(channel, []).append(conn.subscriber)
        writer = threading.Thread(target=conn.writer_loop, name="jv-ws-writer", daemon=True)
        writer.start()
        conn.reader_loop()
        writer.join(timeout=1.0)

    @staticmethod
    def _reject(client: socket.socket, code: int, message: str) -> None:
        body = message.encode("utf-8")
        phrase = {400: "Bad Request", 403: "Forbidden", 503: "Service Unavailable"}.get(code, "Error")
        try:
            client.sendall(f"HTTP/1.1 {code} {phrase}\r\nContent-Type: text/plain\r\n"
                           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                           + body)
            client.close()
        except OSError:
            pass

    def _unregister(self, conn: Connection) -> None:
        with self._lock:
            if conn in self._connections:
                self._connections.remove(conn)
            subs = self._subscribers.get(conn.channel)
            if subs and conn.subscriber in subs:
                subs.remove(conn.subscriber)
            if subs is not None and not subs:
                self._subscribers.pop(conn.channel, None)

    # -- publicacion ---------------------------------------------------------
    @staticmethod
    def _sub_active(sub: "Subscriber") -> bool:
        """Solo entrega a suscriptores cuya lease/conexion siga autorizada."""
        conn = getattr(sub, "conn", None)
        if conn is None:
            return True
        return conn.lease_ok()

    def publish_frame(self, channel: str, meta: dict, payload: bytes) -> int:
        """Publica un fotograma (imagen + metadatos en el mismo mensaje)."""
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
            self._published_frames += 1
        n = 0
        for sub in subs:
            if sub.mode != "video":
                continue
            if not self._sub_active(sub):
                continue
            sub.offer_video(meta, payload)
            n += 1
        return n

    def publish_observation(self, channel: str, observation: dict) -> int:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
            self._published_observations += 1
        n = 0
        for sub in subs:
            if not self._sub_active(sub):
                continue
            sub.offer_observation(observation)
            n += 1
        return n

    def publish_event(self, channel: str, event: dict) -> int:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
            self._published_events += 1
        n = 0
        for sub in subs:
            if not self._sub_active(sub):
                continue
            sub.offer_event(event)
            n += 1
        return n

    def publish_diagnostics(self, channel: str, snapshot: dict) -> int:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
        n = 0
        for sub in subs:
            if sub.mode != "video":
                continue
            if not self._sub_active(sub):
                continue
            sub.offer_diagnostics(snapshot)
            n += 1
        return n

    # -- diagnostico ---------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            conns = list(self._connections)
            channels = {ch: len(subs) for ch, subs in self._subscribers.items()}
            out = {
                "ok": True, "proto": PROTOCOL_VERSION, "host": self.host, "port": self.port,
                "connections": len(conns), "channels": channels,
                "published_frames": self._published_frames,
                "published_observations": self._published_observations,
                "published_events": self._published_events,
                "rejected_auth": self._rejected_auth,
                "uptime_s": (self.now_s() - self._started_at_s) if self._started_at_s else 0.0,
                "subscribers": [
                    {"peer": c.peer[0] if c.peer else None, "channel": c.channel,
                     "mode": c.mode, "lease_id": c.lease_id, "runtime_id": c.runtime_id,
                     "messages": c.sent_messages, "bytes": c.sent_bytes,
                     "stats": c.subscriber.stats()}
                    for c in conns
                ],
            }
        return out

    def channel_stats(self, channel: str) -> dict:
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
            return {"channel": channel, "subscribers": [s.stats() for s in subs]}

    def presentation_reports(self, channel: Optional[str] = None) -> list[dict]:
        """Confirmaciones de presentacion recibidas de los consumidores (selladas por el servidor)."""
        with self._lock:
            if channel is None:
                subs = [s for lst in self._subscribers.values() for s in lst]
            else:
                subs = list(self._subscribers.get(channel, []))
        out: list[dict] = []
        for sub in subs:
            out.extend(sub.present_reports())
        out.sort(key=lambda r: float(r.get("_received_s") or 0.0))
        return out
