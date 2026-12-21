"""Prueba de integración del modo último fotograma de rf-live (sin cámaras reales)."""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
LIVE_JS = os.path.join(REPO, "live", "mjpeg-stream.js")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CamerasHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def do_GET(self):
        body = json.dumps({
            "cod": "200",
            "valores": [{
                "id": 1,
                "descripcion": "Falsa",
                "url_conexion": "http://127.0.0.1:9/cam",
            }],
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_live_latest_replaces_frames_without_queue(tmp_path):
    ws_port = _free_port()
    live_port = _free_port()
    ws = ThreadingHTTPServer(("127.0.0.1", ws_port), _CamerasHandler)
    ws_thread = threading.Thread(target=ws.serve_forever, daemon=True)
    ws_thread.start()

    fake = tmp_path / "fake-ffmpeg.py"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, time\n"
        "i = 0\n"
        "while True:\n"
        "    i += 1\n"
        "    # JPEG mínimo con secuencia reconocible; el endpoint solo separa SOI/EOI.\n"
        "    payload = b'FRAME-' + str(i).encode()\n"
        "    sys.stdout.buffer.write(b'\\xff\\xd8' + payload + b'\\xff\\xd9')\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env.update({
        "LIVE_PORT": str(live_port),
        "RF_WS_URL": f"http://127.0.0.1:{ws_port}/ws.php",
        "LIVE_FFMPEG": str(fake),
        "LIVE_REFRESH_MS": "100",
        "LIVE_LATEST_FPS": "25",
        "LIVE_LATEST_IDLE_MS": "1000",
        "RF_LIVE_TOKEN": "",
    })
    proc = subprocess.Popen(
        ["node", LIVE_JS], env=env, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True,
    )
    base = f"http://127.0.0.1:{live_port}"
    try:
        deadline = time.time() + 8
        first = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/live/latest?id=1", timeout=1) as res:
                    first = (res.status, dict(res.headers), res.read())
                    break
            except Exception:
                time.sleep(0.1)
        assert first is not None, "rf-live no respondió a /live/latest"
        status, headers, body = first
        assert status == 200
        assert headers["Content-Type"] == "image/jpeg"
        assert body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9")
        assert int(headers["X-Frame-Seq"]) >= 1
        assert int(headers["X-Frame-Age-Ms"]) >= 0
        assert "X-Wait-Ms" in headers and "X-Frame-Replaced" in headers
        assert headers["Cache-Control"].startswith("no-store")
        seq = int(headers["X-Frame-Seq"])

        # `after=seq` espera al siguiente o responde 204 sin repetir el viejo.
        with urllib.request.urlopen(
            base + f"/live/latest?id=1&after={seq}", timeout=2
        ) as res2:
            if res2.status == 200:
                h2 = dict(res2.headers)
                assert int(h2["X-Frame-Seq"]) > seq
                assert res2.read().startswith(b"\xff\xd8")
            else:
                assert res2.status == 204
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        ws.shutdown()
        ws.server_close()
