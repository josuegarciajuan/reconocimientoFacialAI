"""Banco de pose en el navegador (/rf/lab, G1): reglas puras en node y assets locales."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from josvision_lab.labui.server import POSE_ASSETS, POSE_ASSETS_DIR, pose_assets_ready

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ASSETS = os.path.join(LAB, "src", "josvision_lab", "labui-assets")


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def test_manifest_matches_local_assets_and_whitelist():
    # El manifiesto se lee de la carpeta que sirve el servidor (checkout o rueda instalada).
    with open(os.path.join(POSE_ASSETS_DIR, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert manifest["library"]["name"] == "@mediapipe/tasks-vision"
    assert manifest["library"]["license"] == "Apache-2.0"
    files = dict(manifest["library"]["files"])
    files[manifest["model"]["file"]] = manifest["model"]
    assert set(files) | {"manifest.json"} == set(POSE_ASSETS)
    for name, meta in files.items():
        path = os.path.join(POSE_ASSETS_DIR, name)
        assert os.path.isfile(path), name
        assert os.path.getsize(path) == meta["bytes"], name
        assert _sha(path) == meta["sha256"], name
    assert pose_assets_ready() is True
    # En el checkout, la carpeta versionada es la misma que sirve el módulo importado.
    if os.path.isdir(ASSETS):
        for name in POSE_ASSETS:
            assert os.path.isfile(os.path.join(ASSETS, name)), name
            assert _sha(os.path.join(ASSETS, name)) == _sha(os.path.join(POSE_ASSETS_DIR, name))


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_bench_js_rules_with_node():
    out = subprocess.run(
        ["node", os.path.join(LAB, "tools", "check_bench_js.js")],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    res = json.loads(out.stdout)
    assert res["ok"] is True and res["checks"] >= 55


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_live_latest_endpoint_and_low_latency_flags(tmp_path):
    repo = os.path.abspath(os.path.join(LAB, "..", ".."))
    src = os.path.join(repo, "live", "mjpeg-stream.js")
    chk = subprocess.run(["node", "--check", src], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr
    text = open(src, encoding="utf-8").read()
    assert '"/live/latest"' in text and "handleLatest" in text
    assert "X-Frame-Seq" in text and "X-Frame-Age-Ms" in text and "X-Wait-Ms" in text
    assert "after" in text and "st.latest =" in text
    assert "nobuffer" in text and "low_delay" in text
    assert "LIVE_LATEST_FPS" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_bench_and_ui_scripts_parse_with_node(tmp_path):
    from josvision_lab.labui.ui import HTML
    import re
    blocks = re.findall(r"<script>([\s\S]*?)</script>", HTML)
    assert len(blocks) == 1
    js = tmp_path / "ui.js"
    js.write_text(blocks[0], encoding="utf-8")
    for path in (js, os.path.join(LAB, "src", "josvision_lab", "labui", "bench.js")):
        chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
    # La UI usa el banco y procesa las cámaras del proyecto (MJPEG) en el navegador:
    # nada de webcam local ni de subir imágenes al servidor.
    assert "detectForVideo" in blocks[0] and "/rf/lab/assets/pose/vision_bundle.mjs" in blocks[0]
    assert "getUserMedia" not in blocks[0] and "mediaDevices" not in blocks[0]
    assert "cam-select" in blocks[0] and "optgroup" in blocks[0]
    assert "Iniciar prueba" in blocks[0] and "Iniciar cámara" not in blocks[0]
    # El banco de cámara consume siempre el último fotograma (long-poll de
    # /live/latest con after=<seq>), nunca un MJPEG continuo que acumule cola.
    assert "pumpLatest" in blocks[0] and "latestUrl" in blocks[0]
    assert "after=" in blocks[0] and "X-Frame-Seq" in blocks[0] and "X-Frame-Age-Ms" in blocks[0]
    assert "latencyVerdict" in blocks[0] and "LAT-01" in blocks[0]
    assert "img.src=cam.live_url" not in blocks[0]
    assert "/rf/admin/api_camaras_lab.php" in blocks[0]
    assert "/ojos/admin/api_camaras_lab.php" in blocks[0]
    assert "sessionStorage" in blocks[0] and "josvision.benchCamera" in blocks[0]
    assert 'id="cam"' in HTML
    # El bucle de captura no llama a fetch: solo copia la imagen MJPEG a un canvas local.
    tick_body = blocks[0].split("function tick(now)")[1].split("function sceneText")[0]
    assert "fetch(" not in tick_body and "detectForVideo(work" in tick_body
    # El fotograma actual de un stream MJPEG se obtiene con createImageBitmap;
    # img.complete no sirve (el stream nunca termina de cargar).
    assert "createImageBitmap" in blocks[0] and "copyFrameToWork" in blocks[0]
    assert "img.complete" not in tick_body and "naturalWidth>=2" in tick_body
    # El canvas del esqueleto es un overlay transparente: no debe tapar la imagen MJPEG.
    assert ".stage canvas{" in HTML and "background:transparent" in HTML
    assert "pointer-events:none;z-index:1" in HTML
    assert ".stage img{" in HTML and "background:#05090e" in HTML
    stop_body = blocks[0].split("function stopBench()")[1].split("function closeDrawer")[0]
    assert "clearRect" in stop_body
