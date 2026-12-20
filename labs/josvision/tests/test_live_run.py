"""M1: live-run sintético (cámara doble + pose inyectada), HUD, suspensión y reproducción."""
import json
import os
import urllib.request

from josvision import JOINTS, Joint, Observation, RunReader, Session, SessionConfig, VirtualClock
from josvision_lab.lab02.live_camera import CLOCK_DOMAIN_LIVE, CameraEvent, LiveCameraSource, ScriptedCamera
from josvision_lab.live.hud import (HtmlHudServer, LiveHudConsumer, format_lines, render_overlay)
from josvision_lab.live.run import (LiveRunConfig, run_live, synthetic_live_inputs,
                                    synthetic_live_scenario)
from josvision_lab.runner import replay_run
from josvision_lab.compare import compare_runs


def test_synthetic_live_scenario_confirm_episodes_and_open_close(tmp_path):
    res = run_live(LiveRunConfig(out=str(tmp_path), run_id="syn", synthetic=True, quiet=True,
                                 report=False, hud="none"))
    assert res["ok"] and res["mode"] == "live-run-synthetic"
    assert res["samples"] > 100 and res["effective_fps"] is not None
    rd = RunReader(res["run_dir"])                       # valida manifiesto, huellas y recuentos
    assert rd.manifest["status"] == "complete"
    events = list(rd.iter_events())
    kinds = {(e.type, e.attrs.get("side"), e.phase) for e in events}
    assert ("arm.raised", "right", "confirmed") in kinds
    assert ("arm.raised", "left", "confirmed") in kinds
    assert ("arms.raised_both", "both", "confirmed") in kinds
    assert ("arms.raised_both", "both", "closed") in kinds
    # todos los eventos referencian observaciones del registro
    sample_ids = {it.obs_id for it in rd.iter_samples() if hasattr(it, "obs_id")}
    for e in events:
        for ref in e.refs.values():
            if ref:
                assert ref in sample_ids


def test_hud_snapshots_show_arm_side_open_episode_fps_age_and_suspension(tmp_path):
    camera, pose_fn, _ = synthetic_live_inputs()
    source = LiveCameraSource(camera, pose_fn, source_id="live-syn-0", session_id="lab02-live",
                              clock_domain=CLOCK_DOMAIN_LIVE, provider_name="synthetic-live")
    cfg = SessionConfig(session_id="lab02-live", profile="lab.arms",
                        capabilities=("observations", "arm.metrics", "arm.episodes"))
    clock = VirtualClock(CLOCK_DOMAIN_LIVE)
    session = Session(cfg, clock)
    hud = LiveHudConsumer()
    assert session.add_consumer(hud).available
    snaps = []
    for item in source:
        session.ingest(item)
        snaps.append(hud.snapshot(clock.now_us(), source=source))
    session.close("end_of_stream")
    # derecha arriba abierta en 2 s
    at2 = [s for s in snaps if 2_000_000 <= s["t_us"] < 3_500_000][0]
    assert at2["arm"]["right"]["phase"] == "raised"
    assert any(e["side"] == "right" for e in at2["episodes_open"])
    assert at2["suspended"] is False and at2["obs"]["age_us"] is not None
    assert at2["fps"] is None or at2["fps"] > 0
    # bilateral abierto alrededor de 10 s
    at10 = [s for s in snaps if 10_000_000 <= s["t_us"] < 11_000_000][0]
    assert at10["arm"]["left"]["phase"] == "raised" and at10["arm"]["right"]["phase"] == "raised"
    assert any(e["type"] == "arms.raised_both" for e in at10["episodes_open"])
    # muñeca izquierda oculta brevemente (9,5-9,75 s): motivo visible, no se inventa
    hidden = [s for s in snaps if 9_500_000 <= s["t_us"] <= 9_700_000]
    assert hidden and all(not s["arm"]["left"]["usable"] or s["arm"]["left"]["reason"] for s in hidden)
    assert any(not s["arm"]["left"]["usable"] and s["arm"]["left"]["reason"] == "wrist_missing"
               for s in hidden)
    # escena vacía al final => suspendido con motivo visible, sin episodios abiertos nuevos
    at_end = [s for s in snaps if s["t_us"] >= 14_600_000][-1]
    assert at_end["suspended"] is True and at_end["suspend_reason"] == "no_subject"
    lines = format_lines(at_end)
    assert any("SUSPENDIDO" in l for l in lines)
    assert any("FPS" in l for l in lines) and any("Brazo IZQ" in l for l in lines)


def test_hud_degraded_recording_runs_without_provider(tmp_path):
    res = run_live(LiveRunConfig(out=str(tmp_path), run_id="syn2", synthetic=True, quiet=True,
                                 report=False, hud="html"))
    rd = RunReader(res["run_dir"])
    m = rd.manifest
    assert m["source"]["origin"] == "live"
    assert m["clock"] == CLOCK_DOMAIN_LIVE
    replay = replay_run(res["run_dir"], str(tmp_path), "rep2", with_report=False)
    assert compare_runs(res["run_dir"], replay["run_dir"]) == []


def test_static_hud_html_is_self_contained(tmp_path):
    res = run_live(LiveRunConfig(out=str(tmp_path), run_id="syn3", synthetic=True, quiet=True,
                                 report=False, hud="html"))
    html_path = os.path.join(tmp_path, "syn3", "live-hud.html")
    assert os.path.isfile(html_path)
    text = open(html_path, encoding="utf-8").read()
    assert "live-run" in text and "DATOS SINTÉTICOS" in text
    assert "src=\"http" not in text and "href=\"http" not in text
    assert "Episodios abiertos" in text and "SUSPENDIDO" in text


def test_html_hud_server_serves_local_page_and_state():
    srv = HtmlHudServer(port=0)
    try:
        assert srv.host == "127.0.0.1"
        srv.update({"samples": 3, "suspended": False, "arm": {}, "episodes_open": [], "joints": {}})
        page = urllib.request.urlopen(srv.url, timeout=5).read().decode("utf-8")
        assert "live-run" in page and "fetch('/state'" in page
        data = json.loads(urllib.request.urlopen(srv.url + "state", timeout=5).read().decode("utf-8"))
        assert data["samples"] == 3 and data["suspended"] is False
    finally:
        srv.close()


def test_render_overlay_draws_skeleton_and_text_with_injected_cv2():
    calls = {"line": 0, "circle": 0, "putText": 0}
    class FakeCv2:
        FONT_HERSHEY_SIMPLEX = 0
        LINE_AA = 0
        def line(self, *a): calls["line"] += 1
        def circle(self, *a): calls["circle"] += 1
        def putText(self, *a): calls["putText"] += 1
        def rectangle(self, *a): return None
    joints = {n: [0.5, 0.5, 1, 0.9] for n in JOINTS}
    snap = {"frame_size": [640, 480], "joints": joints, "arm": {}, "episodes_open": [],
            "suspended": False, "fps": 30.0, "obs": {"age_us": 0}}
    out = render_overlay(FakeCv2(), {"raw": True}, snap)
    assert out == {"raw": True}
    assert calls["line"] > 0 and calls["circle"] > 0 and calls["putText"] > 0


def test_synthetic_scenario_has_no_subject_window_and_expected_duration():
    spec = synthetic_live_scenario()
    assert spec.duration_ms > 0 and spec.rate_hz == 30.0
    assert spec.no_subject and spec.segs
