"""M2: LAB02.1–02.4 conectados a live-run (destello, buzones, Human Pong con filtros, latencia)."""
import json
import os

from josvision import RunReader
from josvision_lab.compare import compare_runs
from josvision_lab.live.flash import (calibrate_flash_delay, detect_flash_frames,
                                      pair_flash_events)
from josvision_lab.live.run import LiveRunConfig, run_live
from josvision_lab.lab02.latency import (analyze_latency, analyze_trace,
                                         detect_change_frames, pair_physical_screen)
from josvision_lab.runner import replay_run
from josvision_lab.__main__ import main as cli_main


def _write_pairs(path, pairs):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"pairs": pairs}, fh)


def test_flash_brightness_detection_and_pairing():
    times = [i * 33_333 for i in range(60)]
    bright = [100.0] * 60
    flash_at = {10, 30, 50}
    for i in flash_at:
        bright[i] = 400.0
        bright[i + 1] = 250.0           # destello dura dos fotogramas
    flashes = detect_flash_frames(times, bright)
    assert flashes == [times[i] for i in sorted(flash_at)]
    events = [times[i] - 40_000 for i in sorted(flash_at)]   # destello físico 40 ms antes
    pairing = pair_flash_events(events, flashes)
    assert pairing["n_pairs"] == 3 and pairing["missed_events"] == []
    calib = calibrate_flash_delay(pairing["pairs"])
    assert calib["median_us"] == 40_000 and calib["usable"] is True
    assert calib["t_err_us"] == max(calib["sigma_us"], calib["p95_us"] - calib["median_us"])


def test_flash_detection_with_explicit_threshold_and_missed_event():
    times = [0, 10, 20, 30]
    bright = [0.0, 0.0, 90.0, 0.0]
    flashes = detect_flash_frames(times, bright, threshold=50.0)
    assert flashes == [20]
    pairing = pair_flash_events([25, 100], flashes, search_window_us=20)
    assert pairing["n_pairs"] == 0 and pairing["missed_events"] == [25, 100]


def test_flash_calibration_rejects_few_samples():
    calib = calibrate_flash_delay([(0, 40_000), (100, 41_000)])
    assert calib["n"] == 2 and calib["usable"] is False and calib["t_err_us"] is not None


def test_live_run_with_pong_filters_mailboxes_and_flash_calibration(tmp_path):
    pairs = [[1_000_000 + i * 100_000, 1_000_000 + i * 100_000 + 42_000 + (i % 3) * 500]
             for i in range(10)]
    pairs_path = str(tmp_path / "flash-pairs.json")
    _write_pairs(pairs_path, pairs)
    res = run_live(LiveRunConfig(
        out=str(tmp_path), run_id="m2", synthetic=True, quiet=True, report=False,
        hud="html", pong=True, pong_side="right", filter="ema",
        mailbox_specs=["fast:4", "slow:2:drop_oldest"], flash_pairs_json=pairs_path,
    ))
    assert res["ok"] and res["samples"] > 100
    assert res["delay_us"] == 42_500 and res["delay_err_us"] > 0
    assert res["flash_calibration"]["usable"] is True
    assert res["calls_per_emitted_frame"] == 1.0          # una inferencia por fotograma emitido
    mb = res["mailboxes"]
    assert mb["fast"]["offered"] == res["samples"] and mb["fast"]["dropped"] > 0
    assert mb["slow"]["offered"] == res["samples"] and mb["slow"]["pending"] <= 2
    assert mb["slow"]["dropped"] == res["samples"] - 2
    rd = RunReader(res["run_dir"])
    assert rd.manifest["calibration"]["status"] == "flash_calibrated"
    assert os.path.isfile(os.path.join(res["run_dir"], "consumers", "paddle.json"))
    assert os.path.isfile(os.path.join(res["run_dir"], "consumers", "mailboxes.json"))
    hud = json.load(open(os.path.join(res["run_dir"], "consumers", "live-hud.json"), encoding="utf-8"))
    assert hud["scope"] == "live_hud_state_only"
    paddle = json.load(open(os.path.join(res["run_dir"], "consumers", "paddle.json"), encoding="utf-8"))
    assert paddle["filter"] == "ema"
    assert any(c[1] == "suspended" for c in paddle["state_changes"])
    # el HUD vertical incluye pala y buzones
    html = open(os.path.join(res["run_dir"], "live-hud.html"), encoding="utf-8").read()
    assert "Pala" in html and "Buzones" in html


def test_live_run_replay_with_consumers_and_mailboxes_is_equivalent(tmp_path):
    res = run_live(LiveRunConfig(
        out=str(tmp_path), run_id="m2r", synthetic=True, quiet=True, report=False,
        hud="none", pong=True, pong_side="left", filter="one_euro",
        mailbox_specs=["a:3", "b:2"],
    ))
    rep = replay_run(res["run_dir"], str(tmp_path), "m2r-rep", with_report=False)
    assert compare_runs(res["run_dir"], rep["run_dir"]) == []


def test_latency_change_detection_pairing_and_trace_analysis():
    times = [i * 10_000 for i in range(600)]
    phys = [0.0] * len(times)
    screen = [0.0] * len(times)
    events = [500_000 + i * 1_000_000 for i in range(5)]
    for t in events:
        idx = t // 10_000
        phys[idx] = 100.0          # impulso de un fotograma
        phys[idx + 1] = 0.0
        lat = 50_000 + (idx % 3) * 10_000
        j = (t + lat) // 10_000
        screen[j] = 100.0
        screen[j + 1] = 0.0
    assert detect_change_frames(times, phys, threshold=50.0)[:5] == [e for e in events]
    p_t = detect_change_frames(times, phys, threshold=50.0)
    s_t = detect_change_frames(times, screen, threshold=50.0)
    pairing = pair_physical_screen(p_t, s_t)
    assert pairing["n_pairs"] == 5 and pairing["missed_physical"] == []
    res = analyze_trace(times, phys, screen, threshold=50.0, expected_events=5)
    assert res["n"] == 5 and res["lost"] == 0
    assert res["p50_us"] == 60_000 and res["p95_us"] == 70_000 and res["max_us"] == 70_000
    assert res["increasing"] is False


def test_latency_reports_missed_physical_events():
    res = analyze_trace([0, 10, 20, 30, 40, 50], [0, 10, 0, 10, 0, 0],
                        [0, 0, 0, 0, 0, 0], threshold=5.0, expected_events=2)
    assert res["detected_physical"] >= 1 and res["n"] == 0
    assert res["lost"] == 2
    out = analyze_latency([(1000, 1042), (2000, 2045)], expected_events=3)
    assert out["n"] == 2 and out["lost"] == 1


def test_cli_flash_and_latency_commands(tmp_path):
    pairs_path = str(tmp_path / "pairs.json")
    _write_pairs(pairs_path, [[i * 100_000, i * 100_000 + 42_000] for i in range(5)])
    out_flash = str(tmp_path / "flash.json")
    assert cli_main(["lab02-flash", "--pairs-json", pairs_path, "--out-json", out_flash]) == 0
    got = json.load(open(out_flash, encoding="utf-8"))
    assert got["median_us"] == 42_000 and got["n"] == 5
    trace = {"times_us": [i * 10_000 for i in range(100)],
             "brightness": [10.0] * 100, "event_times_us": [100_000, 300_000]}
    trace["brightness"][20] = 500.0
    trace["brightness"][40] = 500.0
    trace_path = str(tmp_path / "trace.json")
    json.dump(trace, open(trace_path, "w", encoding="utf-8"))
    assert cli_main(["lab02-flash", "--trace-json", trace_path]) == 0
    lat_path = str(tmp_path / "lat.json")
    _write_pairs(lat_path, [[i * 100_000, i * 100_000 + 60_000] for i in range(4)])
    out_lat = str(tmp_path / "lat-out.json")
    assert cli_main(["lab02-latency", "--pairs-json", lat_path, "--out-json", out_lat]) == 0
    got_lat = json.load(open(out_lat, encoding="utf-8"))
    assert got_lat["p50_us"] == 60_000 and got_lat["schema"] == "josvision.lab02.latency/1"
