"""RT-12: servicio autonomo, health/readiness y marca de despliegue correcta."""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

from josvision_runtime.transport import TransportServer


def _http_get(url, timeout=2.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_readyz_distinguishes_active_from_ready():
    state = {"ready": False, "reasons": ["provider_unavailable"],
             "service_active": True, "provider_available": False}
    srv = TransportServer(secret="", health_provider=lambda: state).start()
    try:
        code, body = _http_get(f"http://127.0.0.1:{srv.port}/healthz")
        assert code == 200 and body["ok"] is True
        code, body = _http_get(f"http://127.0.0.1:{srv.port}/readyz")
        assert code == 503 and body["ok"] is False
        assert body["service_active"] is True and body["provider_available"] is False
        state.update({"ready": True, "reasons": [], "provider_available": True})
        code, body = _http_get(f"http://127.0.0.1:{srv.port}/readyz")
        assert code == 200 and body["ok"] is True
        code, body = _http_get(f"http://127.0.0.1:{srv.port}/nope")
        assert code == 404
    finally:
        srv.stop()


def _run_server(args, timeout=20):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
    return subprocess.run([sys.executable, "-m", "josvision_runtime.server", *args],
                          capture_output=True, text=True, timeout=timeout, env=env)


def test_server_runs_healthily_and_writes_marker_only_after_start(tmp_path):
    marker = tmp_path / "loaded-revision.json"
    r = _run_server(["--source-kind", "synthetic", "--fps", "60", "--provider", "simulated",
                     "--profile", "DIAGNOSTIC", "--port", "0", "--run-seconds", "0.5",
                     "--revision", "deadbeef", "--revision-file", str(marker)])
    assert r.returncode == 0, r.stderr
    info = json.loads(r.stdout.strip().splitlines()[-1])
    assert info["ok"] is True and info["provider_is_real"] is False
    assert int(info["port"]) > 0
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["schema"] == "josvision.revision-marker/1"
    assert data["config"]["profile"] == "DIAGNOSTIC"
    assert data["revision"] and data["fingerprint"]


def test_failed_startup_does_not_mark_revision_as_deployed(tmp_path):
    """T-RT12-04."""
    marker = tmp_path / "loaded-revision.json"
    r = _run_server(["--source-kind", "file_video",
                     "--source-url", str(tmp_path / "no-existe.mp4"),
                     "--profile", "DIAGNOSTIC", "--port", "0", "--run-seconds", "0.2",
                     "--revision-file", str(marker)])
    assert r.returncode == 1
    assert not marker.exists()


def test_server_rejects_non_loopback_host():
    r = _run_server(["--host", "0.0.0.0", "--run-seconds", "0.1"])
    assert r.returncode == 2
