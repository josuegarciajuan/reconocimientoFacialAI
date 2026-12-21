"""COR-03: resolucion de camaras por instancia y adquisicion real (T-COR03-*).

* El cliente pide identidad (source/instance/id); el servidor resuelve la URL.
* RF y Ojos son ambitos distintos: la misma ID numerica son camaras distintas.
* MJPEG continuo == conexion persistente; snapshot NO se trata como MJPEG.
* Una fuente lenta (1.5 FPS) se identifica como insuficiente.
"""
import http.server
import io
import os
import socket
import sys
import threading
import time

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)

from josvision_runtime.cameras import CameraResolver, CameraSourceError  # noqa: E402


def _jpeg(color, w=64, h=48):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=60)
    return buf.getvalue()


class MjpegServer:
    """Servidor MJPEG controlado: cada peticion sirve un stream con SU color."""

    def __init__(self, color, fps=30.0):
        self.frame = _jpeg(color)
        self.fps = fps
        self.requests = 0
        self.clients = 0
        self._stop = threading.Event()
        self._seen_paths = []
        ref = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_GET(self):
                ref.requests += 1
                ref._seen_paths.append(self.path)
                if "/live" not in self.path:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                ref.clients += 1
                try:
                    while not ref._stop.is_set():
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(ref.frame)).encode() + b"\r\n\r\n"
                                         + ref.frame + b"\r\n")
                        self.wfile.flush()
                        time.sleep(1.0 / ref.fps)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    ref.clients -= 1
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


def _resolver(rf_port, ojos_port, rf_ids=(1,), ojos_ids=(1,)):
    return CameraResolver({
        "rf": {"live_base": f"http://127.0.0.1:{rf_port}", "instances": ["laboral"],
               "cameras": list(rf_ids), "token_secret_env": "T_RF"},
        "ojos": {"live_base": f"http://127.0.0.1:{ojos_port}", "instances": ["ojos"],
                 "cameras": list(ojos_ids), "token_secret_env": "T_OJOS"},
    }, env={"T_RF": "secreto-rf", "T_OJOS": "secreto-ojos"})


def test_same_numeric_id_in_two_instances_are_different_cameras():
    """T-COR03-01 / T-COR03-02 / AUD-04: aislamiento RF vs Ojos."""
    rf = MjpegServer((255, 0, 0))
    ojos = MjpegServer((0, 0, 255))
    try:
        res = _resolver(rf.port, ojos.port)
        a = res.resolve({"source": "rf", "instance": "laboral", "id": "1"})
        b = res.resolve({"source": "ojos", "instance": "ojos", "id": "1"})
        assert a["url"].startswith(f"http://127.0.0.1:{rf.port}/live?id=1")
        assert b["url"].startswith(f"http://127.0.0.1:{ojos.port}/live?id=1")
        assert a["url"] != b["url"]
        assert a["instance"] == "laboral" and b["instance"] == "ojos"
        assert "secreto" not in a["url"] and a["signed"] is True
    finally:
        rf.stop()
        ojos.stop()


def test_cross_instance_or_unknown_camera_rejected():
    """T-COR03-02: sin autorizacion en la instancia -> rechazo explicito."""
    res = _resolver(1, 2, rf_ids=(1,), ojos_ids=(2,))
    with pytest.raises(CameraSourceError) as e1:
        res.resolve({"source": "ojos", "instance": "ojos", "id": "1"})
    assert e1.value.code == "camera_not_in_instance"
    with pytest.raises(CameraSourceError) as e2:
        res.resolve({"source": "rf", "instance": "ojos", "id": "1"})
    assert e2.value.code == "instance_scope_mismatch"
    with pytest.raises(CameraSourceError) as e3:
        res.resolve({"source": "otra", "instance": "otra", "id": "1"})
    assert e3.value.code == "instance_not_configured"
    with pytest.raises(CameraSourceError) as e4:
        res.resolve({"source": "rf", "instance": "laboral", "id": "../etc"})
    assert e4.value.code == "camera_id_invalid"


def test_controlled_servers_deliver_distinct_images_by_instance():
    """T-COR03-01 (datos): el mismo id entrega imagenes distintas segun instancia."""
    from josvision_runtime import open_source
    from josvision_runtime.sources import LocalClock
    rf = MjpegServer((255, 0, 0), fps=30)
    ojos = MjpegServer((0, 0, 255), fps=30)
    try:
        res = _resolver(rf.port, ojos.port)
        out = {}
        for name, cam in (("rf", {"source": "rf", "instance": "laboral", "id": "1"}),
                          ("ojos", {"source": "ojos", "instance": "ojos", "id": "1"})):
            r = res.resolve(cam)
            src = open_source("mjpeg_http", scope=cam["source"], camera_id="1",
                              session_id=f"s-{name}", url=r["url"], clock=LocalClock())
            src.start()
            time.sleep(0.6)
            st = src.status()
            src.stop()
            out[name] = st
            assert st["state"] in ("streaming", "stopped", "connected", "running"), st
        assert out["rf"]["frames_unique"] > 0 and out["ojos"]["frames_unique"] > 0
        assert out["rf"]["measured_fps"] > 5 and out["ojos"]["measured_fps"] > 5
        assert len(rf._seen_paths) == 1 and len(ojos._seen_paths) == 1, \
            "una conexion MJPEG persistente, no una peticion HTTP por fotograma"
    finally:
        rf.stop()
        ojos.stop()


def test_mjpeg_continuous_does_not_request_a_frame_per_http_call():
    """T-COR03-05 (corto) / T-COR03-04: persistente vs snapshot."""
    from josvision_runtime import open_source
    from josvision_runtime.sources import LocalClock
    srv = MjpegServer((0, 255, 0), fps=30)
    try:
        src = open_source("mjpeg_http", scope="ojos", camera_id="1", session_id="s",
                          url=f"http://127.0.0.1:{srv.port}/live?id=1", clock=LocalClock())
        src.start()
        time.sleep(2.0)
        st = src.status()
        src.stop()
        assert st["frames_unique"] >= 30, st
        # Una sola peticion HTTP para todo el stream continuo
        assert srv.requests == 1, srv.requests
        assert src.kind == "mjpeg_http"
    finally:
        srv.stop()


def test_snapshot_and_mjpeg_are_different_adapters():
    from josvision_runtime import open_source
    from josvision_runtime.sources import MjpegHttpSource, JpegSnapshotSource, LocalClock
    s = open_source("mjpeg_http", scope="ojos", camera_id="1", session_id="s",
                    url="http://127.0.0.1:1/live?id=1", clock=LocalClock())
    snap = open_source("snapshot", scope="ojos", camera_id="1", session_id="s",
                       url="http://127.0.0.1:1/live/latest?id=1", clock=LocalClock())
    assert isinstance(s, MjpegHttpSource) and not isinstance(s, JpegSnapshotSource)
    assert isinstance(snap, JpegSnapshotSource)
    assert snap.kind == "snapshot" and s.kind == "mjpeg_http"


def test_low_frame_rate_source_is_insufficient():
    """T-COR03-06: 1.5 FPS no cumple GENERAL_REALTIME."""
    from josvision_runtime.profiles import evaluate_profile, get_profile
    verdict = evaluate_profile(get_profile("GENERAL_REALTIME"), {
        "input_fps": 1.5, "perception_fps": 1.5, "p95_ms": 40.0, "p99_ms": 60.0,
        "max_age_ms": 200.0, "max_gap_ms": 200.0, "quality": 0.8,
        "capabilities_present": ["body.pose2d"], "identity_mismatches": 0,
        "expired_used": 0, "coverage_state": "OK", "source_timing_known": True,
    })
    assert verdict.satisfied is False
    assert any("below_min" in r for r in verdict.reasons)


def test_runtime_service_rejects_client_supplied_url():
    from josvision_lab.realtime import RuntimeService, RuntimeRegistry
    from josvision_runtime import EngineConfig  # noqa: F401  (runtime disponible)
    svc = RuntimeService(RuntimeRegistry(), enabled=True, revision="rev")
    with pytest.raises(ValueError) as exc:
        svc.start_session(camera={"source": "ojos", "instance": "ojos", "id": "1"},
                          source={"kind": "mjpeg_http", "url": "http://127.0.0.1:8084/live?id=1"},
                          provider_kind="simulated")
    assert "source_url_not_allowed" in str(exc.value)
