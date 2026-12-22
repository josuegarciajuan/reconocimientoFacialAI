#!/usr/bin/env python3
"""Prueba tecnica de estabilidad (por defecto 10 minutos) de la ruta de leases.

Usa SOLO una fuente sintetica (no humana) y proveedor simulado (diagnostico).
No persiste imagenes: unicamente guarda/emite metricas tecnicas sanitizadas.

Mide:
  * frescura y continuidad de los mensajes JVR1 recibidos (maximo hueco/freeze);
  * reconexion periodica renovando ticket (sin duplicar runtime);
  * recursos del proceso (RSS via /proc/self/statm e hilos activos);
  * invariante de un unico runtime y una unica lease por consumidor.

Uso:
  python3 labs/josvision/tools/lease_stability.py --seconds 600 [--out file.json]

NO sustituye una prueba fisica: es evidencia SYNTHETIC de software.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
for p in (os.path.join(REPO, "packages", "josvision-runtime", "src"),
          os.path.join(REPO, "packages", "josvision", "src"),
          os.path.join(LAB, "src")):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

from josvision_runtime.cameras import CameraResolver  # noqa: E402
from josvision_runtime.manager import SessionManager  # noqa: E402
from josvision_runtime.transport import decode_message  # noqa: E402


class _WS:
    def __init__(self, port, path, timeout=3.0, host="127.0.0.1", tls=False):
        raw = socket.create_connection((host, port), timeout=timeout)
        if tls:
            import ssl
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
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
        self.closed = False
        self.close_code = None
        self._buf = bytearray()

    def send_text(self, text):
        payload = text.encode("utf-8")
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
                        if opcode == 0x8:
                            self.closed = True
                            if len(payload) >= 2:
                                self.close_code = struct.unpack(">H", payload[:2])[0]
                        return opcode, payload
                chunk = self.sock.recv(65536)
                if not chunk:
                    self.closed = True
                    return None
                self._buf += chunk
        except (socket.timeout, TimeoutError):
            return None
        except (ConnectionResetError, OSError):
            self.closed = True
            return None

    def recv_jvr1(self, timeout=0.5):
        frame = self.recv_frame(timeout=timeout)
        if frame is None:
            return None
        opcode, payload = frame
        if opcode != 0x2:
            return None
        try:
            meta, _body = decode_message(payload)
        except Exception:  # noqa: BLE001
            return None
        if meta.get("type") != "frame":
            return None
        return meta

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _rss_kb() -> int:
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            return int(fh.read().split()[1]) * 4
    except Exception:  # noqa: BLE001
        return 0


def run_stability(seconds: float = 600.0, *, reconnect_every_s: float = 30.0,
                  sample_interval_s: float = 1.0, freeze_threshold_s: float = 1.5,
                  fps: float = 20.0) -> dict:
    """Ejecuta la prueba y devuelve metricas tecnicas sanitizadas."""
    manager = SessionManager(
        model_path=None, revision="stability", resolver=CameraResolver({}),
        lease_ttl_s=6.0, lease_heartbeat_interval_s=2.0, lease_grace_s=0.0,
        start_reaper=True)
    httpd = manager.make_http("127.0.0.1", 0)
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read()
                return r.status, (json.loads(raw.decode("utf-8")) if raw else {})
        except Exception as exc:  # noqa: BLE001
            return 0, {"error": {"code": "REQUEST_FAILED", "message": str(exc)}}

    body = {
        "camera": {"source": "lab", "instance": "lab", "id": "stability",
                   "name": "synthetic"},
        "source": {"kind": "synthetic", "fps": fps, "diagnostic": True,
                   "width": 160, "height": 120, "fmt": "jpeg"},
        "profile": "DIAGNOSTIC", "provider": "simulated",
    }
    metrics = {
        "schema": "josvision.lease-stability/1",
        "evidence_level": "SYNTHETIC_VIDEO",
        "physical": False,
        "human_images_persisted": False,
        "requested_seconds": float(seconds),
        "source": "synthetic",
        "provider": "simulated",
    }
    start = time.monotonic()
    threads_start = threading.active_count()
    rss_start = _rss_kb()
    reasons: list[str] = []
    try:
        code, lease = call("POST", "/v1/leases", body)
        if code != 200 or not lease.get("lease_id"):
            return {**metrics, "passed": False, "reasons": ["lease_create_failed"]}
        lease_id = lease["lease_id"]
        runtime_id = lease["runtime_id"]
        # El WebSocket JVR1 vive en el TransportServer (puerto autorizado por el
        # servicio), no en el puerto HTTP de la API loopback.
        ws_port = int((lease.get("transport") or {}).get("port") or manager.transport.port)

        def connect():
            _, tk = call("POST", f"/v1/leases/{lease_id}/ticket", {})
            tr = (tk.get("transport") or {})
            q = urllib.parse.urlencode({
                "channel": tr.get("channel"),
                "lease_id": tr.get("lease_id", lease_id),
                "runtime_id": tr.get("runtime_id", runtime_id),
                "mode": "video", "token": tr.get("ticket")})
            return _WS(ws_port, "/ws?" + q)

        ws = connect()
        frames = 0
        last_frame_t = time.monotonic()
        max_gap = 0.0
        freezes = 0
        in_freeze = False
        reconnects = 0
        last_seq = None
        seq_regressions = 0
        internal_ages_ms: list[float] = []
        runtime_counts: list[int] = []
        lease_counts: list[int] = []
        rss_samples: list[int] = []
        thread_samples: list[int] = []
        input_fps_samples: list[float] = []
        analyzed_fps_samples: list[float] = []
        source_states: set[str] = set()
        last_reconnect = time.monotonic()
        last_sample = 0.0
        last_diag = 0.0
        last_hb = 0.0

        while time.monotonic() - start < seconds:
            now = time.monotonic()
            msg = ws.recv_jvr1(timeout=0.25)
            if msg is not None:
                frames += 1
                frame = msg.get("frame") or {}
                t_recv = frame.get("t_recv_us")
                t_pub = msg.get("t_pub_us")
                if isinstance(t_recv, (int, float)) and isinstance(t_pub, (int, float)):
                    internal_ages_ms.append(max(0.0, (t_pub - t_recv) / 1000.0))
                seq = frame.get("seq")
                if isinstance(seq, int):
                    if last_seq is not None and seq < last_seq:
                        seq_regressions += 1
                    last_seq = seq
                arrival = time.monotonic()
                gap = arrival - last_frame_t
                if gap > max_gap:
                    max_gap = gap
                last_frame_t = arrival
                in_freeze = False
                # Como el navegador: confirmar presentacion y mantener viva la
                # conexion (el TransportServer cierra consumidores inactivos).
                try:
                    ws.send_text(json.dumps({
                        "type": "present", "seq": frame.get("seq"),
                        "frame_id": frame.get("frame_id"),
                        "session_id": runtime_id}))
                except Exception:  # noqa: BLE001
                    ws.closed = True
            # Si el servicio cerro la conexion, reconectar con nuevo ticket.
            if ws.closed:
                ws.close()
                ws = connect()
                reconnects += 1
                last_reconnect = time.monotonic()
                last_frame_t = time.monotonic()
                in_freeze = False
            # Heartbeat de la lease cada ~2 s.
            if now - last_hb >= 2.0:
                call("POST", f"/v1/leases/{lease_id}/heartbeat", {})
                last_hb = now
            # Reconexion periodica renovando ticket (sin duplicar runtime).
            if now - last_reconnect >= reconnect_every_s:
                ws.close()
                ws = connect()
                reconnects += 1
                last_reconnect = time.monotonic()
                last_frame_t = time.monotonic()
                in_freeze = False
            if now - last_sample >= sample_interval_s:
                last_sample = now
                # /v1/leases es barato y no dispara readiness (que recarga el
                # modelo); evita que el propio muestreo cargue el servicio.
                _, st = call("GET", "/v1/leases")
                runtime_counts.append(len(st.get("runtimes") or []))
                lease_counts.append(len(st.get("leases") or []))
                rss_samples.append(_rss_kb())
                thread_samples.append(threading.active_count())
            # Diagnostico del motor (input/analyzed fps, estado de fuente) cada 5 s.
            if now - last_diag >= 5.0:
                last_diag = now
                _, ls = call("GET", f"/v1/leases/{lease_id}")
                status = ls.get("status") or {}
                m = status.get("metrics") or {}
                if isinstance(m.get("input_fps"), (int, float)):
                    input_fps_samples.append(float(m["input_fps"]))
                if isinstance(m.get("analyzed_fps"), (int, float)):
                    analyzed_fps_samples.append(float(m["analyzed_fps"]))
                if isinstance(status.get("source_state"), str):
                    source_states.add(status["source_state"])
            # Deteccion de congelacion: contar cada episodio una sola vez y sin
            # reiniciar last_frame_t (eso ocultaria el hueco real).
            if (time.monotonic() - last_frame_t) > freeze_threshold_s and not in_freeze:
                freezes += 1
                in_freeze = True

        ws.close()
        elapsed = time.monotonic() - start
        rss_end = _rss_kb()
        threads_end = threading.active_count()
        call("DELETE", f"/v1/leases/{lease_id}")
        time.sleep(1.2)
        _, final_st = call("GET", "/status")
        final_runtimes = len(final_st.get("runtimes") or [])
        final_leases = len(final_st.get("leases") or [])

        metrics.update({
            "elapsed_s": round(elapsed, 2),
            "frames_received": frames,
            "avg_fps": round(frames / elapsed, 2) if elapsed > 0 else 0.0,
            "max_gap_s": round(max_gap, 3),
            "internal_age_max_ms": round(max(internal_ages_ms), 2) if internal_ages_ms else None,
            "internal_age_p95_ms": (
                round(sorted(internal_ages_ms)[max(0, int(len(internal_ages_ms) * 0.95) - 1)], 2)
                if internal_ages_ms else None),
            "freezes_over_threshold": freezes,
            "input_fps_min": min(input_fps_samples) if input_fps_samples else None,
            "input_fps_max": max(input_fps_samples) if input_fps_samples else None,
            "analyzed_fps_min": min(analyzed_fps_samples) if analyzed_fps_samples else None,
            "analyzed_fps_max": max(analyzed_fps_samples) if analyzed_fps_samples else None,
            "source_states": sorted(source_states),
            "reconnects": reconnects,
            "seq_regressions": seq_regressions,
            "runtime_count_min": min(runtime_counts) if runtime_counts else None,
            "runtime_count_max": max(runtime_counts) if runtime_counts else None,
            "lease_count_min": min(lease_counts) if lease_counts else None,
            "lease_count_max": max(lease_counts) if lease_counts else None,
            "rss_start_kb": rss_start,
            "rss_end_kb": rss_end,
            "rss_growth_kb": rss_end - rss_start,
            "rss_samples_max_kb": max(rss_samples) if rss_samples else None,
            "threads_start": threads_start,
            "threads_end": threads_end,
            "threads_max": max(thread_samples) if thread_samples else None,
            "final_leases": final_leases,
            "final_runtimes": final_runtimes,
            "runtime_id": runtime_id,
        })
        if frames == 0:
            reasons.append("no_frames_received")
        if runtime_counts and (max(runtime_counts) != 1 or min(runtime_counts) != 1):
            reasons.append("runtime_count_not_always_one")
        if lease_counts and (max(lease_counts) != 1 or min(lease_counts) != 1):
            reasons.append("lease_count_not_always_one")
        if freezes > 0:
            reasons.append(f"freezes={freezes}")
        if seq_regressions > 0:
            reasons.append("sequence_regressions")
        if final_leases != 0 or final_runtimes != 0:
            reasons.append("resources_not_cleaned")
        if (rss_end - rss_start) > 200 * 1024:
            reasons.append("rss_growth_excessive")
        if threads_end - threads_start > 8:
            reasons.append("thread_growth_excessive")
        metrics["passed"] = not reasons
        metrics["reasons"] = reasons
        return metrics
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        try:
            manager.stop_all()
        except Exception:  # noqa: BLE001
            pass


def _parse_ws_target(base_url: str) -> dict:
    from urllib.parse import urlsplit
    u = urlsplit(base_url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("base_url debe ser http(s)://host[:puerto]/rf/lab")
    tls = u.scheme == "https"
    port = u.port or (443 if tls else 80)
    return {"host": u.hostname, "port": int(port), "tls": tls,
            "public": f"{u.scheme}://{u.hostname}:{port}{u.path.rstrip('/')}"}


def run_stability_labui(
        base_url: str = "http://127.0.0.1:8790/rf/lab", seconds: float = 600.0, *,
        runtime_url: str = "http://127.0.0.1:8795", reconnect_every_s: float = 30.0,
        sample_interval_s: float = 1.0, freeze_threshold_s: float = 1.5,
        fps: float = 20.0) -> dict:
    """Estabilidad por la RUTA DESPLEGADA (LabUI/Apache -> runtime autonomo).

    No usa un ``SessionManager`` in-process: atraviesa la API de sesiones de
    LabUI, su proxy WebSocket ``/rf/lab/ws`` y el servicio real
    ``rf-josvision-runtime``. Solo fuente sintetica + proveedor simulado.
    """
    api_base = base_url.rstrip("/")
    ws_target = _parse_ws_target(api_base)
    runtime_base = (runtime_url or "").rstrip("/")

    def _request(url, method="GET", body=None, timeout=5.0):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw.decode("utf-8")) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                return exc.code, {}
        except Exception as exc:  # noqa: BLE001
            return 0, {"error": {"code": "REQUEST_FAILED", "message": str(exc)}}

    def call(method, path, body=None):
        return _request(api_base + path, method, body)

    def counts():
        # Preferimos /v1/leases (barato, sin recargar el modelo en readiness).
        if runtime_base:
            code, st = _request(runtime_base + "/v1/leases")
            if code == 200:
                return len(st.get("runtimes") or []), len(st.get("leases") or [])
        code, st = call("GET", "/api/realtime/status")
        rt = (st.get("realtime") if isinstance(st, dict) else {}) or {}
        sessions = rt.get("sessions") or []
        runtimes = {s.get("runtime_id") for s in sessions if s.get("runtime_id")}
        return len(runtimes), len(rt.get("leases") or sessions)

    body = {
        "camera": {"source": "lab", "instance": "lab", "id": "stability",
                   "name": "synthetic"},
        "source": {"kind": "synthetic", "fps": fps, "diagnostic": True,
                   "width": 160, "height": 120, "fmt": "jpeg"},
        "profile": "DIAGNOSTIC", "provider": "simulated",
    }
    metrics = {
        "schema": "josvision.lease-stability/1",
        "route": "deployed_labui",
        "base_url": ws_target["public"],
        "evidence_level": "SYNTHETIC_VIDEO",
        "physical": False,
        "human_images_persisted": False,
        "requested_seconds": float(seconds),
        "source": "synthetic",
        "provider": "simulated",
    }
    start = time.monotonic()
    threads_start = threading.active_count()
    rss_start = _rss_kb()
    reasons: list[str] = []
    try:
        code, resp = call("POST", "/api/realtime/sessions", body)
        session = (resp or {}).get("session") or {}
        lease_id = session.get("lease_id") or session.get("session_id")
        if code != 200 or not lease_id:
            return {**metrics, "passed": False, "reasons": ["lease_create_failed"],
                    "error": resp}
        state = {
            "lease_id": lease_id,
            "runtime_id": session.get("runtime_id"),
            "ws_path": (session.get("transport") or {}).get("ws_path") or "/rf/lab/ws",
            "connect_failed": False,
        }
        lease_recreations = 0
        lease_expirations = 0

        def _new_session():
            nonlocal lease_recreations
            # Si la lease propia expiró: se recrea para la MISMA camara, como
            # hace el cliente de LabUI (reutiliza el runtime si otra lease vive).
            c, r = call("POST", "/api/realtime/sessions", body)
            s = (r or {}).get("session") or {}
            lid = s.get("lease_id") or s.get("session_id")
            if c != 200 or not lid:
                return None
            tr = s.get("transport") or {}
            state["lease_id"] = lid
            state["runtime_id"] = s.get("runtime_id")
            state["ws_path"] = tr.get("ws_path") or "/rf/lab/ws"
            lease_recreations += 1
            if not tr.get("ticket"):
                return None
            return tr

        def connect():
            code, tk = call("POST",
                            f"/api/realtime/sessions/{state['lease_id']}/ticket", {})
            t = (tk or {}).get("transport") or {}
            if code != 200 or not t.get("ticket"):
                t = _new_session()
                if t is None:
                    state["connect_failed"] = True
                    return None
            lease_q = t.get("lease_id") or state["lease_id"]
            rid_q = t.get("runtime_id") or state["runtime_id"]
            q = urllib.parse.urlencode({
                "channel": t.get("channel"), "lease_id": lease_q,
                "runtime_id": rid_q, "mode": "video", "token": t.get("ticket")})
            return _WS(ws_target["port"], f"{state['ws_path']}?{q}",
                       host=ws_target["host"], tls=ws_target["tls"])

        ws = connect()
        if ws is None:
            return {**metrics, "passed": False,
                    "reasons": ["ws_connect_failed"]}
        frames = 0
        last_frame_t = time.monotonic()
        max_gap = 0.0
        freezes = 0
        in_freeze = False
        reconnects = 0
        last_seq = None
        seq_regressions = 0
        internal_ages_ms: list[float] = []
        runtime_counts: list[int] = []
        lease_counts: list[int] = []
        rss_samples: list[int] = []
        thread_samples: list[int] = []
        input_fps_samples: list[float] = []
        analyzed_fps_samples: list[float] = []
        source_states: set[str] = set()
        last_reconnect = time.monotonic()
        last_sample = 0.0
        last_diag = 0.0
        last_hb = 0.0

        while time.monotonic() - start < seconds:
            now = time.monotonic()
            msg = ws.recv_jvr1(timeout=0.25)
            if msg is not None:
                frames += 1
                frame = msg.get("frame") or {}
                t_recv = frame.get("t_recv_us")
                t_pub = msg.get("t_pub_us")
                if isinstance(t_recv, (int, float)) and isinstance(t_pub, (int, float)):
                    internal_ages_ms.append(max(0.0, (t_pub - t_recv) / 1000.0))
                seq = frame.get("seq")
                if isinstance(seq, int):
                    if last_seq is not None and seq < last_seq:
                        seq_regressions += 1
                    last_seq = seq
                arrival = time.monotonic()
                gap = arrival - last_frame_t
                if gap > max_gap:
                    max_gap = gap
                last_frame_t = arrival
                in_freeze = False
                try:
                    ws.send_text(json.dumps({
                        "type": "present", "seq": frame.get("seq"),
                        "frame_id": frame.get("frame_id"),
                        "session_id": state["runtime_id"]}))
                except Exception:  # noqa: BLE001
                    ws.closed = True
            if ws.closed:
                ws.close()
                new_ws = connect()
                if new_ws is None:
                    break
                ws = new_ws
                reconnects += 1
                last_reconnect = time.monotonic()
                last_frame_t = time.monotonic()
                in_freeze = False
            if now - last_hb >= 2.0:
                hb_code, _hb = call(
                    "POST", f"/api/realtime/sessions/{state['lease_id']}/heartbeat", {})
                last_hb = now
                if hb_code != 200:
                    # Lease expirada: recrear (connect -> _new_session) y seguir.
                    lease_expirations += 1
                    ws.close()
                    new_ws = connect()
                    if new_ws is None:
                        break
                    ws = new_ws
                    reconnects += 1
                    last_reconnect = time.monotonic()
                    last_frame_t = time.monotonic()
                    in_freeze = False
            if now - last_reconnect >= reconnect_every_s:
                ws.close()
                new_ws = connect()
                if new_ws is None:
                    break
                ws = new_ws
                reconnects += 1
                last_reconnect = time.monotonic()
                last_frame_t = time.monotonic()
                in_freeze = False
            if now - last_sample >= sample_interval_s:
                last_sample = now
                rc, lc = counts()
                runtime_counts.append(rc)
                lease_counts.append(lc)
                rss_samples.append(_rss_kb())
                thread_samples.append(threading.active_count())
            if now - last_diag >= 5.0:
                last_diag = now
                code, ls = call("GET", f"/api/realtime/sessions/{state['lease_id']}")
                m = (ls or {}).get("metrics") or {}
                if isinstance(m.get("input_fps"), (int, float)):
                    input_fps_samples.append(float(m["input_fps"]))
                if isinstance(m.get("analyzed_fps"), (int, float)):
                    analyzed_fps_samples.append(float(m["analyzed_fps"]))
                if isinstance((ls or {}).get("source_state"), str):
                    source_states.add(ls["source_state"])
            if (time.monotonic() - last_frame_t) > freeze_threshold_s and not in_freeze:
                freezes += 1
                in_freeze = True

        ws.close()
        elapsed = time.monotonic() - start
        rss_end = _rss_kb()
        threads_end = threading.active_count()
        call("DELETE", f"/api/realtime/sessions/{state['lease_id']}")
        # El runtime cierra el ultimo runtime tras la gracia configurada; se
        # espera de forma acotada antes de declarar fugas.
        final_runtimes = final_leases = None
        final_deadline = time.monotonic() + 12.0
        while time.monotonic() < final_deadline:
            final_runtimes, final_leases = counts()
            if final_runtimes == 0 and final_leases == 0:
                break
            time.sleep(0.5)

        metrics.update({
            "elapsed_s": round(elapsed, 2),
            "frames_received": frames,
            "avg_fps": round(frames / elapsed, 2) if elapsed > 0 else 0.0,
            "max_gap_s": round(max_gap, 3),
            "internal_age_max_ms": round(max(internal_ages_ms), 2) if internal_ages_ms else None,
            "internal_age_p95_ms": (
                round(sorted(internal_ages_ms)[max(0, int(len(internal_ages_ms) * 0.95) - 1)], 2)
                if internal_ages_ms else None),
            "freezes_over_threshold": freezes,
            "input_fps_min": min(input_fps_samples) if input_fps_samples else None,
            "input_fps_max": max(input_fps_samples) if input_fps_samples else None,
            "analyzed_fps_min": min(analyzed_fps_samples) if analyzed_fps_samples else None,
            "analyzed_fps_max": max(analyzed_fps_samples) if analyzed_fps_samples else None,
            "source_states": sorted(source_states),
            "reconnects": reconnects,
            "seq_regressions": seq_regressions,
            "runtime_count_min": min(runtime_counts) if runtime_counts else None,
            "runtime_count_max": max(runtime_counts) if runtime_counts else None,
            "lease_count_min": min(lease_counts) if lease_counts else None,
            "lease_count_max": max(lease_counts) if lease_counts else None,
            "rss_start_kb": rss_start,
            "rss_end_kb": rss_end,
            "rss_growth_kb": rss_end - rss_start,
            "rss_samples_max_kb": max(rss_samples) if rss_samples else None,
            "threads_start": threads_start,
            "threads_end": threads_end,
            "threads_max": max(thread_samples) if thread_samples else None,
            "final_leases": final_leases,
            "final_runtimes": final_runtimes,
            "runtime_id": state["runtime_id"],
            "lease_recreations": lease_recreations,
            "lease_expirations": lease_expirations,
            "connect_failed": bool(state["connect_failed"]),
        })
        if frames == 0:
            reasons.append("no_frames_received")
        if state["connect_failed"]:
            reasons.append("ws_connect_failed")
        if lease_recreations > 0:
            reasons.append(f"lease_recreated={lease_recreations}")
        if runtime_counts and (max(runtime_counts) != 1 or min(runtime_counts) != 1):
            reasons.append("runtime_count_not_always_one")
        if lease_counts and (max(lease_counts) != 1 or min(lease_counts) != 1):
            reasons.append("lease_count_not_always_one")
        if freezes > 0:
            reasons.append(f"freezes={freezes}")
        if seq_regressions > 0:
            reasons.append("sequence_regressions")
        if final_leases != 0 or final_runtimes != 0:
            reasons.append("resources_not_cleaned")
        if (rss_end - rss_start) > 200 * 1024:
            reasons.append("rss_growth_excessive")
        if threads_end - threads_start > 8:
            reasons.append("thread_growth_excessive")
        metrics["passed"] = not reasons
        metrics["reasons"] = reasons
        return metrics
    except Exception as exc:  # noqa: BLE001
        return {**metrics, "passed": False,
                "reasons": [f"exception:{type(exc).__name__}: {exc}"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Estabilidad de leases (sintetica)")
    ap.add_argument("--seconds", type=float, default=600.0)
    ap.add_argument("--reconnect-every", type=float, default=30.0)
    ap.add_argument("--target", choices=("service", "labui"), default="labui",
                    help="service=SessionManager in-process; labui=ruta desplegada LabUI/Apache")
    ap.add_argument("--base-url", default="http://127.0.0.1:8790/rf/lab",
                    help="URL publica de LabUI (p. ej. http://127.0.0.1:8790/rf/lab o https://host/rf/lab)")
    ap.add_argument("--runtime-url", default="http://127.0.0.1:8795",
                    help="URL loopback de rf-josvision-runtime para contar runtimes/leases")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    if args.target == "labui":
        result = run_stability_labui(
            args.base_url, args.seconds, runtime_url=args.runtime_url,
            reconnect_every_s=args.reconnect_every)
    else:
        result = run_stability(args.seconds, reconnect_every_s=args.reconnect_every)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"metricas escritas en {args.out}")
    print(text)
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
