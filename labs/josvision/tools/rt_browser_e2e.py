#!/usr/bin/env python3
"""E2E de navegador para LAT-01 (T-RT05-08 / T-RT10-15 / T-RT10-18).

Levanta el laboratorio real (LabUiServer), intercepta la API de camaras y el
modo «ultimo fotograma» con una escena controlada (JPEG con el numero de
fotograma codificado en barras), abre LAT-01 en Chromium (Playwright), inicia la
prueba y comprueba con un ORACULO INDEPENDIENTE (lectura de pixeles del canvas):

* el numero de fotograma pintado en la imagen mostrada == seq analizada == seq presentada;
* la imagen y el esqueleto salen del mismo fotograma (sin desfase);
* la latencia fisica se muestra como SIN MEDIR (no 0);
* los FPS de percepcion se informan realmente y el veredicto no finge tiempo real;
* el informe exportado no contiene imagenes, URLs ni credenciales.

Codigos: 0 = PASS; 1 = fallo; 3 = falta Playwright/Chromium (no ejecutado).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
if os.path.isdir(os.path.join(REPO, "packages", "josvision", "src")):
    sys.path.insert(0, os.path.join(REPO, "packages", "josvision", "src"))
if os.path.isdir(os.path.join(REPO, "labs", "josvision", "src")):
    sys.path.insert(0, os.path.join(REPO, "labs", "josvision", "src"))
if os.path.isdir(os.path.join(REPO, "packages", "josvision-runtime", "src")):
    sys.path.insert(0, os.path.join(REPO, "packages", "josvision-runtime", "src"))

W, H = 320, 240


def make_frame(seq: int) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (W, H), (18, 24, 36))
    d = ImageDraw.Draw(img)
    for i in range(8):
        on = (seq >> i) & 1
        x0 = 10 + i * 18
        d.rectangle([x0, 10, x0 + 12, 10 + (24 if on else 8)],
                    fill=(56, 189, 248) if on else (50, 60, 80))
    d.rectangle([40 + (seq * 7) % 200, 120, 60 + (seq * 7) % 200, 160], fill=(245, 158, 11))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=72)
    return buf.getvalue()


DECODE_JS = """
() => {
  const c = document.getElementById('camf');
  if (!c || !c.width) return null;
  const ctx = c.getContext('2d');
  let seq = 0;
  for (let i = 0; i < 8; i++) {
    const x = Math.round((10 + i * 18 + 6) * c.width / %d);
    const y = Math.round(14 * c.height / %d);
    const px = ctx.getImageData(x, y, 1, 1).data;
    if (px[1] > 120 && px[2] > 170) seq |= (1 << i);
  }
  return { seq, width: c.width, height: c.height,
           hasOverlay: !!document.getElementById('ovl'),
           overlayWidth: (document.getElementById('ovl') || {}).width || 0,
           report: (typeof bench !== 'undefined' && bench) ? bench.lastReport : null,
           benchSeq: (typeof bench !== 'undefined' && bench) ? bench.presentedSeq : null,
           analyzedSeq: (typeof bench !== 'undefined' && bench) ? bench.analyzedSeq : null,
           hud: (document.getElementById('bench-out') || {}).textContent || '' };
}
""" % (W, H)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "skipped": True, "reason": f"playwright: {exc}"}))
        return 3

    from josvision_lab.labui.server import LabUiServer
    from josvision_lab.labui.store import LabStore, default_state_path
    from josvision_lab.realtime import RuntimeRegistry
    out_root = os.path.join("/tmp/opencode", f"rt-e2e-{os.getpid()}")
    os.makedirs(out_root, exist_ok=True)
    # Estado de laboratorio de prueba: G1 aprobado y GL listo (solo para abrir LAT-01).
    prep = LabStore(default_state_path(out_root), runtime=RuntimeRegistry())
    if "G1" not in prep._state["gates"]:
        prep.gate_ready("G1", revision="e2e", checks=["e2e"])
        for cid in ("PER-01", "PER-02", "PER-03"):
            a = prep.record_attempt(cid, outcome="passed", notes="preparacion e2e")
            prep.decide(cid, decision="accepted", note="preparacion e2e", attempt_id=a["id"])
        prep.gate_ready("GL", revision="e2e", checks=["e2e"])
    srv = LabUiServer(port=0, out_root=out_root, repo_root=REPO)
    srv.start()
    state = {"seq": 0, "frozen": None, "served": 0}
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx = browser.new_context(accept_downloads=True)
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))

            def cam_api(route):
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "schema": "rf.cameras-lab/1", "instance": "laboral",
                    "cameras": [{"id": "1", "name": "Sintetica E2E", "instance": "laboral",
                                 "live_url": "/rf/live?id=1&token=t"}]}))

            def cam_api_empty(route):
                route.fulfill(status=200, content_type="application/json", body=json.dumps({
                    "schema": "rf.cameras-lab/1", "instance": "ojos", "cameras": []}))

            def latest(route):
                if state["frozen"] is None:
                    state["seq"] += 1
                    seq = state["seq"]
                else:
                    seq = state["frozen"]
                state["served"] += 1
                body = make_frame(seq)
                route.fulfill(status=200, headers={
                    "Content-Type": "image/jpeg", "Cache-Control": "no-store",
                    "X-Frame-Seq": str(seq), "X-Frame-Generation": "1",
                    "X-Frame-At": str(int(time.time() * 1000)),
                    "X-Frame-Age-Ms": "15", "X-Wait-Ms": "3",
                    "X-Frame-Skipped": "0", "X-Frame-Same": "0",
                    "X-Source-Seq": str(seq),
                }, body=body)

            page.route("**/rf/admin/api_camaras_lab.php", cam_api)
            page.route("**/ojos/admin/api_camaras_lab.php", cam_api_empty)
            page.route("**/rf/live/latest*", latest)
            page.goto(srv.url, wait_until="domcontentloaded")
            page.wait_for_function("() => typeof S !== 'undefined' && S && S.cards && S.cards.length === 43",
                                   timeout=20000)
            page.evaluate("() => openCard('LAT-01')")
            page.wait_for_selector('#cam-select option[value="rf:1"]', state="attached",
                                   timeout=10000)
            page.select_option("#cam-select", "rf:1")
            page.wait_for_function("() => { const b=document.getElementById('cam-start'); return b && !b.disabled; }",
                                   timeout=10000)
            page.click("#cam-start")
            page.wait_for_function(
                "() => typeof bench !== 'undefined' && bench && bench.lastReport && bench.analyzedSeq >= 6",
                timeout=int(args.timeout * 1000), polling=150)
            # congela la escena en un fotograma conocido y deja asentar el pipeline
            time.sleep(0.2)
            frozen = state["seq"]
            state["frozen"] = frozen
            page.wait_for_function(
                "f => bench.analyzedSeq === f && bench.presentedSeq === f && "
                "bench.lastReport && bench.lastReport.source.seq === f", arg=frozen,
                timeout=60000, polling=150)
            oracle = page.evaluate(DECODE_JS)
            report = oracle["report"]
            checks = {
                "oracle_decoded_seq": oracle["seq"],
                "presented_seq": oracle["benchSeq"],
                "analyzed_seq": oracle["analyzedSeq"],
                "report_seq": report["source"]["seq"],
                "sync_ok_report": report["synchronization"]["ok"],
                "analyzed_fps": report["source"]["analyzedFps"],
                "input_fps": report["source"]["inputFps"],
                "verdict_label": report["verdict"]["label"],
                "physical": report["latency"]["physical"],
                "diagnostics": [d["code"] for d in report.get("diagnostics", [])],
                "hud_has_sync": "Imagen y esqueleto del mismo fotograma" in oracle["hud"],
                "hud_has_state": "ESTADO LAT-01" in oracle["hud"],
                "overlay_present": oracle["hasOverlay"],
                "overlay_width": oracle["overlayWidth"],
            }
            assert oracle["seq"] == frozen, checks
            assert oracle["benchSeq"] == frozen and oracle["analyzedSeq"] == frozen, checks
            assert checks["sync_ok_report"] is True, checks
            assert oracle["overlayWidth"] == W, checks
            assert isinstance(checks["analyzed_fps"], int), checks
            # Honestidad: con percepcion por debajo del minimo jamas se etiqueta "Tiempo real"
            if checks["analyzed_fps"] < 20:
                assert checks["verdict_label"] != "Tiempo real", checks
            assert checks["physical"] == "SIN MEDIR", checks
            assert checks["hud_has_sync"] and checks["hud_has_state"], checks
            assert "FRAME_RESULT_MISMATCH" not in checks["diagnostics"], checks
            assert report["profile"]["version"] == "general-realtime/1", checks
            # exportacion: sin imagenes ni credenciales
            downloads = []
            page.on("download", lambda d: downloads.append(d))
            page.click("#lat-export")
            waited = 0
            while not downloads and waited < 15000:
                page.wait_for_timeout(200)
                waited += 200
            assert downloads, "no se inicio la descarga del informe"
            path = downloads[0].path()
            exported = open(path, encoding="utf-8").read()
            assert "token" not in exported and "live_url" not in exported and "data:image" not in exported
            exp_json = json.loads(exported)
            checks["exported_card"] = exp_json.get("card")
            assert exp_json.get("card") == "LAT-01"
            browser.close()
            result = {
                "ok": True, "schema": "josvision.rt-browser-e2e/1",
                "checks": checks, "page_errors": errors,
                "frames_served": state["served"],
                "basis": "oraculo independiente: barras binarias del numero de fotograma leidas del canvas",
            }
            text = json.dumps(result, ensure_ascii=False, indent=2)
            if args.out:
                with open(args.out, "w", encoding="utf-8") as fh:
                    fh.write(text)
            print(text)
            return 0
    except Exception as exc:  # noqa: BLE001
        diag = {}
        try:
            diag = page.evaluate("""() => ({mode: (typeof bench!=='undefined'&&bench)?bench.mode:null,
                analyzedSeq: bench?bench.analyzedSeq:null, presentedSeq: bench?bench.presentedSeq:null,
                analyzedTimes: bench?bench.analyzedTimes.length:null, frames: bench?bench.frames:null,
                gotFirst: bench?bench.gotFirst:null, lastReport: !!(bench&&bench.lastReport),
                runId: bench?bench.runId:null, same: bench?bench.lastSame:null,
                afterSeq: bench?bench.afterSeq:null, gen: bench?bench.gen:null})""")
        except Exception as e2:  # noqa: BLE001
            diag = {"diag_error": str(e2)}
        diag["served"] = state["served"]
        diag["frozen"] = state["frozen"]
        diag["freeze_seq"] = state["seq"]
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "page_errors": errors,
                  "diag": diag}
        text = json.dumps(result, ensure_ascii=False)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(text)
        print(text)
        return 1
    finally:
        srv.stop()


if __name__ == "__main__":
    sys.exit(main())
