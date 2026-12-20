"""Evaluador de intervalos con referencias sintéticas conocidas (oráculo propio)."""
import pytest

from josvision_lab.lab01.evaluate import (
    NO_CALCULABLE, evaluate_intervals, evaluate_take, interval_iou, match_intervals,
)

PROFILE = {
    "version": "test-v1",
    "evaluation": {
        "iou_threshold": 0.5,
        "pilot": {"min_hits_per_type": 9, "expected_per_type": 10,
                  "types": ["left", "right", "both"],
                  "max_duplicates_sustained": 0, "max_episodes_control_minute": 0,
                  "max_missing_data_penalties": 0},
    },
}


def iv(side, start, end, id=None):
    return {"side": side, "start_ms": start, "end_ms": end, **({"id": id} if id else {})}


def test_iou_known_values():
    assert interval_iou(iv("left", 0, 1000), iv("left", 0, 1000)) == 1.0
    assert interval_iou(iv("left", 0, 1000), iv("left", 500, 1500)) == pytest.approx(500 / 1500)
    assert interval_iou(iv("left", 0, 1000), iv("left", 1000, 2000)) == 0.0


def test_exact_matches_false_positives_and_omissions():
    refs = [iv("left", 1000, 5000), iv("left", 8000, 12000), iv("right", 1000, 5000)]
    dets = [iv("left", 1000, 5000), iv("left", 8000, 12000), iv("left", 20000, 22000),
            iv("right", 1000, 5000)]
    r = evaluate_intervals(refs, dets, iou_threshold=0.5)
    L, R = r["per_type"]["left"], r["per_type"]["right"]
    assert (L["hits"], L["omissions"], L["false_positives"]) == (2, 0, 1)
    assert L["precision"] == pytest.approx(2 / 3) and L["sensitivity"] == 1.0
    assert (R["hits"], R["omissions"], R["false_positives"]) == (1, 0, 0)
    assert r["totals"]["hits"] == 3 and r["totals"]["false_positives"] == 1


def test_omission_and_iou_threshold():
    refs = [iv("right", 1000, 5000), iv("right", 8000, 12000)]
    dets = [iv("right", 1000, 5000), iv("right", 8000, 8100)]  # IoU 100/4000 < 0.5
    r = evaluate_intervals(refs, dets, iou_threshold=0.5)
    m = r["per_type"]["right"]
    assert m["hits"] == 1 and m["omissions"] == 1 and m["false_positives"] == 1
    assert m["precision"] == 0.5 and m["sensitivity"] == 0.5


def test_tie_break_prefers_earliest_start_deterministically():
    # Un empate exacto de IoU: la detección más temprana debe emparejarse con la referencia
    # más temprana (desempate determinista por inicio más temprano).
    refs = [iv("left", 1000, 3000, "r1"), iv("left", 2000, 4000, "r2")]
    dets = [iv("left", 1000, 3000, "d1"), iv("left", 2000, 4000, "d2")]
    res = match_intervals(refs, dets, iou_threshold=0.5)
    pairs = {(m["ref"]["id"], m["det"]["id"]) for m in res["matches"]}
    assert pairs == {("r1", "d1"), ("r2", "d2")}
    # Repetir con orden invertido produce el mismo emparejamiento.
    res2 = match_intervals(list(reversed(refs)), list(reversed(dets)), iou_threshold=0.5)
    assert {(m["ref"]["id"], m["det"]["id"]) for m in res2["matches"]} == pairs


def test_denominator_zero_is_no_calculable():
    r = evaluate_intervals([], [iv("left", 0, 1000)], iou_threshold=0.5)
    L = r["per_type"]["left"]
    assert L["sensitivity"] == NO_CALCULABLE
    assert L["precision"] == 0.0
    r2 = evaluate_intervals([iv("left", 0, 1000)], [], iou_threshold=0.5)
    assert r2["per_type"]["left"]["precision"] == NO_CALCULABLE
    assert r2["per_type"]["left"]["sensitivity"] == 0.0
    r3 = evaluate_intervals([], [], iou_threshold=0.5)
    assert r3["per_type"]["left"]["precision"] == NO_CALCULABLE
    assert r3["per_type"]["right"]["sensitivity"] == NO_CALCULABLE


def test_boundary_error_ms():
    refs = [iv("left", 1000, 5000)]
    dets = [iv("left", 1140, 5170)]
    r = evaluate_intervals(refs, dets, iou_threshold=0.5)
    be = r["per_type"]["left"]["boundary_error"]
    assert be["start_abs_mean_ms"] == 140.0
    assert be["end_abs_mean_ms"] == 170.0
    assert be["abs_max_ms"] == 170.0


def test_bilateral_from_events_is_not_duplicated(tmp_path):
    from josvision import RunReader
    from josvision_lab.lab01.evaluate import detected_intervals
    from josvision_lab import scenarios as sc
    from josvision_lab.runner import run_scenario
    res = run_scenario(sc.t02_both(), str(tmp_path), "both", with_report=False)
    dets = detected_intervals(RunReader(res["run_dir"]).iter_events())
    # Un único episodio bilateral (los individuales quedan absorbidos).
    assert [d["side"] for d in dets] == ["both"]
    refs = [iv("both", 1000, 31000)]
    r = evaluate_intervals(refs, dets, iou_threshold=0.5)
    assert r["per_type"]["both"]["hits"] == 1
    assert r["per_type"]["both"]["false_positives"] == 0
    assert r["per_type"]["left"]["detections"] == 0 and r["per_type"]["right"]["detections"] == 0


def test_pilot_criteria_and_unevaluated_proportion():
    refs = [iv("left", i * 5000, i * 5000 + 2000) for i in range(10)]
    dets = [iv("left", i * 5000 + 20, i * 5000 + 2000) for i in range(10)]
    out = evaluate_take(refs, dets, profile=PROFILE, take_id="B-synth",
                        control_window_ms=(43000, 44000), sustained_window_ms=(60000, 90000),
                        total_ms=100_000, evaluable_ms=85_000, gaps_ms=[])
    assert out["criteria_pilot"]["type_left"]["result"] == "PASS"
    assert out["criteria_pilot"]["type_right"]["result"] == NO_CALCULABLE
    assert out["criteria_pilot"]["duplicates_sustained"]["result"] == "PASS"
    assert out["criteria_pilot"]["control_episodes"]["result"] == "PASS"
    assert out["unevaluated_proportion"] == 0.15
    assert out["overall"] in ("PASS", "PARTIAL")


def test_pilot_fails_with_control_episode_and_missing_data():
    refs = [iv("left", 1000, 3000)]
    dets = [iv("left", 1000, 3000), iv("right", 500, 800), iv("right", 700, 900)]
    out = evaluate_take(refs, dets, profile=PROFILE,
                        control_window_ms=(0, 600), sustained_window_ms=(0, 1000),
                        total_ms=1000, evaluable_ms=1000, gaps_ms=[(900, 1100)])
    assert out["criteria_pilot"]["control_episodes"]["result"] == "FAIL"
    assert out["criteria_pilot"]["missing_data_penalties"]["value"] == 1
    assert out["criteria_pilot"]["duplicates_sustained"]["result"] == "FAIL"
    assert out["overall"] == "FAIL"


def test_always_abstaining_never_passes():
    refs = [iv("left", 1000, 3000)]
    out = evaluate_take(refs, [], profile=PROFILE)
    assert out["per_type"]["left"]["hits"] == 0
    assert out["overall"] == "FAIL"
