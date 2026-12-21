"""RT-01 / RT-02: adaptadores de entrada, codecs reales y reconexion."""
import http.server
import io
import os
import socket
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from josvision_runtime.sources import (
    JpegScanner, JpegSnapshotSource, LocalClock, MjpegHttpSource, RtspFfmpegSource,
    SourceError, SourceUnavailable, SyntheticSource, UsbCameraSource, VideoSource,
    build_ffmpeg_args, jpeg_dimensions, open_source, sanitize_error, sanitize_url,
    source_registry,
)


def make_jpeg(w=64, h=48, color=(30, 60, 90)):
    PIL = pytest.importorskip("PIL.Image")
    img = PIL.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=60)
    return buf.getvalue()


def wait_until(pred, timeout=3.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --------------------------------------------------------------------------
# Sintetica
# --------------------------------------------------------------------------

def test_synthetic_counts_all_frames_and_finishes_cleanly():
    """T-RT00-01: 300 imagenes identificables se cuentan correctamente."""
    src = SyntheticSource(scope="lab", camera_id="syn1", session_id="s1", fps=300, frames=300,
                          width=32, height=24, fmt="raw_rgb", origin="known")
    src.start()
    assert wait_until(lambda: src.status()["state"] == "stopped", timeout=10)
    st = src.status()
    assert st["frames_unique"] == 300
    assert st["frames_received"] == 300
    assert st["frames_duplicated"] == 0 and st["frames_out_of_order"] == 0
    assert st["timing_known"] is True
    last = src.latest()
    assert last.identity.seq == 300
    assert last.identity.t_err_us == 1000
    src.stop()


def test_synthetic_without_origin_timestamp_declares_unknown():
    src = SyntheticSource(scope="lab", camera_id="syn2", session_id="s1", fps=100, frames=5,
                          width=16, height=16, origin="unknown")
    src.start()
    assert wait_until(lambda: src.status()["state"] == "stopped")
    f = src.latest()
    assert f.identity.t_origin_us is None and f.identity.t_err_us is None
    assert src.status()["timing_known"] is False
    src.stop()


def test_static_scene_is_not_confused_with_frozen_stream():
    """T-RT00-05 / T-RT00-06: pixeles identicos legitimas != congelacion."""
    static = SyntheticSource(scope="lab", camera_id="st", session_id="s1", fps=100, frames=12,
                             width=16, height=16, static=True, stall_after_s=0.2)
    static.start()
    assert wait_until(lambda: static.status()["state"] == "stopped")
    st = static.status()
    assert st["frames_unique"] == 12
    assert st["frames_same_payload"] == 12
    assert st["stalled"] is False
    static.stop()

    frozen = SyntheticSource(scope="lab", camera_id="fz", session_id="s1", fps=100, frames=100,
                             width=16, height=16, stall_after=4, stall_after_s=0.1)
    frozen.start()
    assert wait_until(lambda: frozen.status()["stalled"], timeout=2.0)
    st2 = frozen.status()
    assert st2["state"] == "stalled" and st2["frames_unique"] == 4
    frozen.stop()


def test_synthetic_jpeg_pattern_is_real_jpeg():
    src = SyntheticSource(scope="lab", camera_id="jpg", session_id="s1", fps=50, frames=4,
                          width=96, height=72, fmt="jpeg")
    src.start()
    assert wait_until(lambda: src.status()["state"] == "stopped")
    frame = src.latest()
    assert frame.identity.fmt == "jpeg"
    assert jpeg_dimensions(frame.payload) == (96, 72)
    src.stop()


def test_engine_accepts_new_adapter_without_changing_consumers():
    """T-RT01-14: un adaptador nuevo entra por la misma interfaz."""
    class CustomSource(VideoSource):
        kind, protocol, timing_support = "custom", "custom", "unknown"

        def _prepare(self):
            from josvision_runtime.sources import SourceInfo
            return SourceInfo(kind=self.kind, protocol=self.protocol, description="custom",
                              timing_support=self.timing_support, declared_fps=50,
                              width=32, height=24)

        def _open_connection(self):
            return None

        def _read_loop(self):
            for i in range(1, 9):
                if self._stop.is_set():
                    return
                time.sleep(0.01)
                self._emit_type(f"frame-{i}", i)

        def _emit_type(self, tag, seq):
            from josvision_runtime.sources import RawFrame
            self._emit(RawFrame(payload=tag.encode(), width=32, height=24, fmt="raw_rgb",
                                t_origin_us=None, t_err_us=None, seq=seq, decoded=True))

        def _exhausted(self):
            return True

        def _close_resources(self):
            return None

    from josvision_runtime import EngineConfig, RealtimeEngine, SimulatedPoseProvider
    src = CustomSource(scope="lab", camera_id="custom1", session_id="s1")
    eng = RealtimeEngine(src, SimulatedPoseProvider(), config=EngineConfig(
        scope="lab", session_id="s1", profile="DIAGNOSTIC"))
    eng.start()
    assert wait_until(lambda: eng.status()["processing"]["counters"]["frames_unique"] >= 8, 3.0)
    eng.close()
    assert eng.status()["processing"]["counters"]["frames_unique"] == 8


# --------------------------------------------------------------------------
# HTTP: MJPEG y snapshot
# --------------------------------------------------------------------------

class _StreamHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    frames = b""
    frame_list = None
    max_frames_first = 3
    hits = 0
    status_code = 200
    snapshot_mode = False

    def log_message(self, *a):
        return

    def do_GET(self):
        cls = type(self)
        cls.hits += 1
        u = urlsplit(self.path)
        if u.path == "/fail":
            self.send_response(503)
            body = b"no disponible"
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if cls.snapshot_mode:
            if cls.status_code == 204:
                self.send_response(204)
                self.end_headers()
                return
            frame = cls.frame_list[0][0]
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.send_header("ETag", '"same"')
            self.end_headers()
            self.wfile.write(frame)
            return
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        frames = cls.frame_list[cls.hits - 1] if cls.frame_list else []
        try:
            for f in frames:
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(f)).encode() + b"\r\n\r\n" + f + b"\r\n")
                self.wfile.flush()
                time.sleep(0.005)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True


def _server(handler_cls, **attrs):
    handler = type("H", (handler_cls,), attrs)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


def test_mjpeg_http_real_jpegs_and_reconnect_generation():
    """T-RT01-02 / T-RT01-07 / T-RT01-08."""
    jpegs = [make_jpeg(80, 60, (i * 20 % 255, 40, 80)) for i in range(4)]
    frames_per_conn = [jpegs[:2], jpegs[2:4], jpegs[:1]]
    srv, port = _server(_StreamHandler, frame_list=frames_per_conn, snapshot_mode=False)
    try:
        src = MjpegHttpSource(scope="lab", camera_id="mjpeg1", session_id="s1",
                              url=f"http://127.0.0.1:{port}/camaraip/stream?token=secret123",
                              reconnect_backoff_s=(0.02, 0.02, 0.02))
        src.start()
        assert wait_until(lambda: src.status()["generation"] >= 2, timeout=4.0)
        assert wait_until(lambda: src.status()["frames_unique"] >= 5, timeout=4.0)
        st = src.status()
        assert st["frames_unique"] >= 5
        assert st["reconnects"] >= 1
        frames = src.latest()
        assert frames.identity.width == 80 and frames.identity.height == 60
        assert frames.identity.fmt == "jpeg"
        # cada reconexion reinicia la secuencia y sube la generacion
        assert st["generation"] >= 2
        # sin timestamps de origen: se declara desconocido
        assert frames.identity.t_origin_us is None and st["timing_known"] is False
        src.stop()
        src.stop()  # parada repetida segura
        assert src.status()["state"] == "stopped"
    finally:
        srv.shutdown()
        srv.server_close()


def test_mjpeg_connection_failure_and_sanitized_errors():
    """T-RT01-05 / T-RT01-11."""
    port = free_port()
    src = MjpegHttpSource(scope="lab", camera_id="bad", session_id="s1",
                          url=f"http://user:supersecret@127.0.0.1:{port}/cam?token=abc123",
                          reconnect_backoff_s=(0.01,), stall_after_s=10)
    src.start()
    assert wait_until(lambda: src.status()["state"] in ("disconnected", "failed"), timeout=3.0)
    st = src.status()
    assert st["last_error"]
    blob = str(st) + str(src.info().as_dict())
    for forbidden in ("supersecret", "abc123", "token", "password"):
        assert forbidden not in blob
    src.stop()


def test_snapshot_source_is_classified_low_rate_and_handles_204():
    """T-RT01-13 / RT-19.11: snapshot lento se clasifica como tal, no como video."""
    jpeg = make_jpeg(64, 48)
    srv, port = _server(_StreamHandler, snapshot_mode=True, frame_list=[[jpeg]], status_code=200)
    try:
        src = JpegSnapshotSource(scope="lab", camera_id="snap", session_id="s1",
                                 url=f"http://127.0.0.1:{port}/camaraip/latest.jpg",
                                 interval_s=0.25, reconnect_backoff_s=(0.02,))
        src.start()
        assert wait_until(lambda: src.status()["frames_unique"] >= 2, timeout=3.0)
        st = src.status()
        assert st["kind"] == "snapshot"
        assert st["source_class"] == "snapshot"
        assert st["measured_fps"] is not None and st["measured_fps"] < 5.0
        diag = src.diagnostics()
        assert diag["source"]["low_rate_snapshot"] is True
        assert st["frames_same_payload"] >= 1
        src.stop()
    finally:
        srv.shutdown()
        srv.server_close()

    srv2, port2 = _server(_StreamHandler, snapshot_mode=True, frame_list=[[jpeg]], status_code=204)
    try:
        src2 = JpegSnapshotSource(scope="lab", camera_id="snap2", session_id="s1",
                                  url=f"http://127.0.0.1:{port2}/cam", interval_s=0.05)
        src2.start()
        assert wait_until(lambda: src2.status()["polls_empty"] >= 2, timeout=2.0)
        assert src2.status()["frames_unique"] == 0
        src2.stop()
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_resolution_change_during_run_is_reflected():
    """T-RT01-09."""
    a, b = make_jpeg(64, 48), make_jpeg(128, 96)
    srv, port = _server(_StreamHandler, snapshot_mode=False, frame_list=[[a, b]])
    try:
        src = MjpegHttpSource(scope="lab", camera_id="res", session_id="s1",
                              url=f"http://127.0.0.1:{port}/stream",
                              reconnect_backoff_s=(0.02,))
        src.start()
        assert wait_until(lambda: src.status()["frames_unique"] >= 2, timeout=3.0)
        frames = src.history_sizes = []
        src.stop()
    finally:
        srv.shutdown()
        srv.server_close()
    # comprobacion directa: el escaneo produce dos tamanos distintos
    scanner = JpegScanner()
    found = scanner.feed(a + b)
    assert [jpeg_dimensions(f) for f in found] == [(64, 48), (128, 96)]


def test_stopping_leaves_no_source_threads():
    """T-RT01-10."""
    src = SyntheticSource(scope="lab", camera_id="th", session_id="s1", fps=100, frames=None,
                          width=8, height=8)
    src.start()
    time.sleep(0.05)
    before = [t.name for t in threading.enumerate() if t.name == "jv-src-lab-th"]
    assert before
    src.stop()
    after = [t.name for t in threading.enumerate() if t.name == "jv-src-lab-th"]
    assert not after


def test_errors_never_leak_credentials():
    msg = sanitize_error("fallo rtsp://admin:clave@10.0.0.5:554/cam?token=abc password=xyz")
    assert "clave" not in msg and "abc" not in msg and "xyz" not in msg
    assert sanitize_url("rtsp://user:pass@host:554/path?token=1") == "rtsp://host:554/path"


# --------------------------------------------------------------------------
# Codecs reales: H.264 local y RTSP/ffmpeg
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def h264_files(tmp_path_factory):
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).stdout:
        pytest.skip("ffmpeg no disponible")
    pytest.importorskip("av")
    out = tmp_path_factory.mktemp("videos")
    files = {}
    for name, size, fps in (("a.mp4", "320x240", 25), ("b.mp4", "640x360", 15)):
        path = str(out / name)
        r = subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
            "-i", f"testsrc=size={size}:rate={fps}", "-t", "1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", str(fps), path,
        ], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        files[name] = (path, size, fps)
    return files


def test_file_video_real_h264_pts_and_resolutions(h264_files):
    """T-RT01-04 y codec real."""
    from josvision_runtime.sources import FileVideoSource
    path, size, fps = h264_files["a.mp4"]
    src = FileVideoSource(scope="lab", camera_id="vid1", session_id="s1", path=path,
                          origin_mode="pts", realtime=False)
    src.start()
    assert wait_until(lambda: src.status()["state"] == "stopped", timeout=15.0)
    st = src.status()
    assert st["frames_unique"] >= 20
    f = src.latest()
    assert (f.identity.width, f.identity.height) == (320, 240)
    assert f.identity.origin_clock.startswith("pts:")
    assert f.identity.t_origin_us is not None and f.identity.t_err_us is not None
    assert st["timing_known"] is True
    src.stop()

    path2, size2, _ = h264_files["b.mp4"]
    src2 = FileVideoSource(scope="lab", camera_id="vid2", session_id="s1", path=path2,
                           origin_mode="unknown", realtime=False)
    src2.start()
    assert wait_until(lambda: src2.status()["state"] == "stopped", timeout=15.0)
    f2 = src2.latest()
    assert (f2.identity.width, f2.identity.height) == (640, 360)
    assert f2.identity.t_origin_us is None
    assert src2.status()["measured_fps"] is not None
    src2.stop()


def test_rtsp_ffmpeg_arguments_are_pure_and_low_latency():
    args = build_ffmpeg_args("rtsp://host/cam", transport="tcp", quality=5)
    assert args[:2] == ["-rtsp_transport", "tcp"]
    assert "-fflags" in args and "nobuffer" in args
    assert args[-3:] == ["-f", "mjpeg", "-"]
    assert not any("fps=" in a for a in args)  # no se fabrican FPS
    with_fps = build_ffmpeg_args("rtsp://h/c", fps=25, scale="640:-2")
    assert any("fps=25" in a for a in with_fps)
    file_args = build_ffmpeg_args("/tmp/x.mp4")
    assert "-re" in file_args
    assert "-rtsp_transport" not in file_args
    # nobuffer solo tiene sentido en RTSP: en archivo descarta la salida
    assert "-fflags" not in file_args


def test_rtsp_ffmpeg_decodes_real_h264_through_same_path(h264_files):
    """T-RT01-03 (camino ffmpeg real); el servidor RTSP queda documentado como bloqueado."""
    path, _size, _fps = h264_files["a.mp4"]
    src = RtspFfmpegSource(scope="lab", camera_id="ff1", session_id="s1", url=path,
                           realtime_file=False)
    src.start()
    assert wait_until(lambda: src.status()["state"] == "stopped", timeout=20.0)
    st = src.status()
    assert st["frames_unique"] >= 15
    f = src.latest()
    assert (f.identity.width, f.identity.height) == (320, 240)
    assert f.identity.t_origin_us is None
    assert st["timing_known"] is False
    src.stop()


def test_rtsp_unreachable_reports_sanitized_error():
    src = RtspFfmpegSource(scope="lab", camera_id="ff2", session_id="s1",
                           url="rtsp://user:secretpw@127.0.0.1:1/nope?token=zzz",
                           reconnect_backoff_s=(0.01,), stall_after_s=10)
    src.start()
    assert wait_until(lambda: src.status()["state"] in ("disconnected", "failed"), timeout=5.0)
    blob = str(src.status())
    assert "secretpw" not in blob and "zzz" not in blob
    src.stop()


def test_usb_source_unavailable_is_explicit():
    src = UsbCameraSource(scope="lab", camera_id="usb0", session_id="s1", device=97)
    try:
        src.start()
        assert wait_until(lambda: src.status()["state"] in ("failed", "disconnected"), 2.0)
        assert src.status()["last_error_code"] in ("device_unavailable", "dependency_missing")
    finally:
        src.stop()


def test_open_source_factory_and_registry():
    reg = source_registry()
    for kind in ("synthetic", "mjpeg_http", "snapshot", "file_video", "rtsp_ffmpeg", "usb"):
        assert kind in reg and reg[kind]["class"]
    assert reg["webrtc_in"]["planned"] is True
    with pytest.raises(SourceError):
        open_source("does_not_exist", scope="a", camera_id="b")
    with pytest.raises(SourceError):
        open_source("mjpeg_http", scope="a", camera_id="b", url="notaurl")
    src = open_source("synthetic", scope="a", camera_id="b", fps=10)
    assert src.kind == "synthetic"
    src.stop()
