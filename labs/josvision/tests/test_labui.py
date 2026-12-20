"""UI local de laboratorio (/rf/lab): rutas, ejecución de comprobaciones y estados."""
import json
import time
import urllib.error
import urllib.request

import pytest

from josvision_lab.labui.checks import CHECKS, check_defs_public, check_live_real
from josvision_lab.labui.server import LabUiServer


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read().decode("utf-8")


def _post(url, obj):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def test_labui_rejects_non_loopback_host():
    with pytest.raises(ValueError):
        LabUiServer(host="0.0.0.0", port=0)


def test_labui_page_status_and_run_check(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        assert srv.host == "127.0.0.1" and srv.url.endswith("/rf/lab")
        code, page = _get(srv.url)
        assert code == 200
        assert "JosVision · Laboratorio" in page and "/rf/lab/api/status" in page
        assert "/rf/lab/api/run" in page
        assert "src=\"http" not in page and "href=\"http" not in page
        code, status = _get(srv.url + "/api/status")
        assert code == 200
        st = json.loads(status)
        ids = [c["id"] for c in st["checks"]]
        for expected in ("live-synthetic", "live-replay", "lab02-synthetic", "lab03-synthetic",
                         "lab04-synthetic", "lab05-synthetic", "tests", "verify-lab00", "live-real"):
            assert expected in ids
        assert st["env"]["url"].endswith("/rf/lab")
        assert st["jobs"] == []
        # lanzar una comprobación ligera y esperar resultado
        code, resp = _post(srv.url + "/api/run", {"check": "lab05-synthetic"})
        assert code == 200 and resp["job"]["status"] in ("running", "passed")
        jid = resp["job"]["id"]
        job = None
        for _ in range(120):
            _, raw = _get(srv.url + "/api/job/" + jid)
            job = json.loads(raw)
            if job["status"] != "running":
                break
            time.sleep(0.25)
        assert job is not None and job["status"] == "passed", job
        assert job["summary"]["choreo"]["valid"] is True
        assert "late_300ms_mean_us" in job["summary"]["rhythm"]
        # el estado refleja el último trabajo y su resumen
        _, raw = _get(srv.url + "/api/status")
        st2 = json.loads(raw)
        assert any(j["id"] == jid and j["status"] == "passed" for j in st2["jobs"])
        # comprobación desconocida -> 404
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(srv.url + "/api/run", {"check": "no-existe"})
        assert exc.value.code == 404
    finally:
        srv.stop()


def test_labui_real_check_skipped_without_model_and_defs_public():
    defs = check_defs_public()
    assert len(defs) == len(CHECKS)
    real = [d for d in defs if d["id"] == "live-real"][0]
    assert real["needs_model"] is True
    out = check_live_real({"model": None})
    assert out["status"] == "skipped" and "puerta 1" in out["summary"]["reason"].lower()
    out2 = check_live_real({"model": "/no/existe.onnx"})
    assert out2["status"] == "failed"
