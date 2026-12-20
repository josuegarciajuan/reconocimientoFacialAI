import json
import os
import re
import pytest

from josvision_lab import scenarios as sc
from josvision_lab.report import extract_data
from josvision_lab.runner import run_scenario
from josvision_lab.wall_timing import evaluate_wall_move as ev

MS = 1000


@pytest.mark.parametrize("move,recv,verdict,reason,age", [
    (-50, 210, "no_penalty", "before_signal", 260),
    (150, 230, "no_penalty", "interval_touches_limit", 80),
    (310, 390, "penalizable", "after_reaction_margin", 80),
    (310, 660, "unevaluated", "expired", 350),
    (180, 260, "no_penalty", "interval_touches_limit", 80),       # 180-30=150: toca el límite
    (181, 261, "penalizable", "after_reaction_margin", 80),        # 1 ms más allá
    (310, 610, "penalizable", "after_reaction_margin", 300),       # edad == 300 ms: todavía válida
    (310, 611, "unevaluated", "expired", 301),
])
def test_wall_timing_cases_and_exact_limits(move, recv, verdict, reason, age):
    r = ev(move * MS, recv * MS)
    assert (r["verdict"], r["reason"], r["age_us"]) == (verdict, reason, age * MS)


@pytest.mark.parametrize("kw,reason", [({"tracking_reliable": False}, "track_unreliable"),
                                       ({"camera_calibrated": False}, "camera_moved_uncalibrated"),
                                       ({"clocks_comparable": False}, "clocks_incomparable"),
                                       ({"movement_confirmed": False}, "movement_not_confirmed")])
def test_wall_timing_abstains_with_recoverable_reason(kw, reason):
    r = ev(310 * MS, 390 * MS, **kw)
    assert r["verdict"] == "unevaluated" and r["reason"] == reason


def test_wall_parameters_are_independent():
    assert ev(310 * MS, 390 * MS, reaction_us=400 * MS)["verdict"] == "no_penalty"
    assert ev(310 * MS, 390 * MS, err_us=200 * MS)["verdict"] == "no_penalty"
    assert ev(310 * MS, 660 * MS, ttl_us=400 * MS)["verdict"] == "penalizable"


def test_report_contains_exact_samples_and_results(tmp_path):
    r = run_scenario(sc.t02_both_staggered(), str(tmp_path), "r")
    text = open(os.path.join(r["run_dir"], "report.html"), encoding="utf-8").read()
    for ident in ("jv-play", "jv-pause", "jv-back", "jv-fwd", "jv-slider", "jv-canvas", "jv-timeline", "jv-inspect", "DATOS SINTÉTICOS"):
        assert f'id="{ident}"' in text or ident in text
    assert "http://" not in text.replace("</", "") and "https://" not in text and "src=" not in text   # sin recursos remotos
    data = extract_data(text)
    src = [json.loads(l) for l in open(os.path.join(r["run_dir"], "samples.jsonl"))]
    assert len(data["samples"]) == len(src) == r["summary"]["admitted"]
    for a, b in zip(data["samples"], src):
        assert a["i"] == b["obs_id"] and a["t"] == b["t_origin_us"]
        assert a["j"]["right_wrist"][1] == b["data"]["joints"]["right_wrist"]["y"]
    evs = [json.loads(l) for l in open(os.path.join(r["run_dir"], "events.jsonl"))]
    assert [e["event_id"] for e in data["events"]] == [e["event_id"] for e in evs]
    assert data["consumers"]["paddle"]["samples_used"] == len(data["consumers"]["paddle"]["trajectory"])
    assert data["origin"] == "synthetic"
