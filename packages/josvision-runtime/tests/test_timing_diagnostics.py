"""RT-00 / RT-03 / RT-09: identidad, relojes, contadores, estadistica y diagnostico."""
import math
import os
import sys

import pytest

from josvision_runtime.diagnostics import (
    FrameCounters, TimeSeries, diagnose, percentile, slope_per_s, summarize,
)
from josvision_runtime.timing import (
    ClockDomainError, CoverageContract, FrameIdentity, OffsetTrack, comparable, elapsed_us,
    evaluate_coverage,
)


def ident(**kw):
    base = dict(scope="rf", camera_id="1", session_id="s1", generation=1, seq=1,
                t_origin_us=1_000_000, origin_clock="mono:h", t_err_us=1000,
                t_recv_us=1_010_000, recv_clock="mono:h", width=640, height=480, fmt="jpeg")
    base.update(kw)
    return FrameIdentity(**base)


def test_identity_isolation_between_instances_with_same_camera_id():
    """T-RT01-01: RF y Ojos con el mismo id numerico nunca comparten estado."""
    a = ident(scope="rf", camera_id="1")
    b = ident(scope="ojos", camera_id="1")
    assert a.source_key != b.source_key
    assert a.frame_id != b.frame_id
    assert not a.same_frame(b)


def test_identity_requires_explicit_clock_and_valid_fields():
    with pytest.raises(ValueError):
        ident(width=0)
    with pytest.raises(ValueError):
        FrameIdentity(scope="rf", camera_id="1", session_id="s", generation=0, seq=0,
                      t_origin_us=5, origin_clock=None, t_err_us=1, t_recv_us=10,
                      recv_clock="mono:h", width=2, height=2, fmt="jpeg")
    with pytest.raises(ValueError):
        ident(t_err_us=-1)


def test_frame_identity_matches_and_ages():
    f = ident(seq=7, t_origin_us=2_000_000, t_recv_us=2_010_000)
    assert f.matches(frame_id=f.frame_id, generation=1, seq=7, scope="rf", camera_id="1")
    assert not f.matches(frame_id=f.frame_id, generation=2)
    assert not f.matches(frame_id=ident(seq=8).frame_id)
    assert f.origin_age_us(2_050_000, "mono:h") == 50_000
    assert f.origin_age_us(2_050_000, "mono:other") is None
    assert f.origin_known and f.timing_known


def test_source_without_timestamps_declares_uncertainty():
    """T-RT01-12: sin timestamp de origen no se inventa."""
    f = ident(t_origin_us=None, origin_clock=None, t_err_us=None)
    assert not f.origin_known and not f.timing_known
    assert f.origin_age_us(9_000_000, "mono:h") is None
    assert f.recv_age_us(1_020_000, "mono:h") == 10_000


def test_clock_domains_are_not_comparable():
    assert comparable("mono:h", "mono:h")
    assert not comparable("mono:h", "virtual:main")
    assert not comparable("", "")
    with pytest.raises(ClockDomainError):
        elapsed_us(1, "mono:a", 2, "mono:b")


def test_offset_track_constant_offset_and_drift_and_restart():
    """T-RT09-03 / 04 / 05."""
    track = OffsetTrack()
    assert track.estimate(1_000_000) is None
    # desfase artificial de 5 s
    for i in range(6):
        track.add_pair(5_000_000 + i * 100_000, i * 100_000)
    est = track.estimate(1_000_000)
    assert abs(est.t_ref_us - 6_000_000) <= 10_000
    assert est.method in ("linear_fit", "two_point")
    # deriva: 1000 ppm
    drift = OffsetTrack()
    for i in range(50):
        t_local = i * 1_000_000
        t_ref = 100_000 + t_local + int(t_local * 0.001)
        drift.add_pair(t_ref, t_local)
    est2 = drift.estimate(60_000_000)
    assert est2.drift_ppm > 500
    # reinicio del reloj de la fuente
    restarts = OffsetTrack()
    for i in range(4):
        restarts.add_pair(10_000_000 + i * 1000, i * 1000)
    restarts.add_pair(1_000, 4000)  # salto atras = reinicio
    assert restarts.restarts == 1
    assert restarts.samples() == 1


def test_coverage_contract_states():
    c = CoverageContract(min_rate_hz=10, max_gap_us=250_000, max_age_us=500_000, min_samples=2)
    now = 1_000_000
    ok = evaluate_coverage(c, [700_000, 800_000, 900_000], now_us=now)
    assert ok.state == "OK" and ok.evaluable
    assert evaluate_coverage(c, [], now_us=now).state == "INSUFFICIENT_COVERAGE"
    assert evaluate_coverage(c, [700_000], now_us=now).reason == "too_few_samples"
    expired = evaluate_coverage(c, [100_000, 200_000], now_us=now)
    assert expired.state == "EXPIRED"
    gap = evaluate_coverage(c, [500_000, 900_000], now_us=now)
    assert gap.state == "INSUFFICIENT_COVERAGE" and gap.reason == "gap_exceeds_max"
    lost = evaluate_coverage(c, [700_000, 800_000], now_us=now, source_lost=True)
    assert lost.state == "SOURCE_LOST"
    over = evaluate_coverage(c, [700_000, 800_000], now_us=now, inference_overload=True)
    assert over.state == "INFERENCE_OVERLOAD"
    slow = CoverageContract(min_rate_hz=30, max_gap_us=250_000, max_age_us=500_000, min_samples=2)
    degraded = evaluate_coverage(slow, [700_000, 800_000, 900_000], now_us=now)
    assert degraded.state == "DEGRADED"


def test_counters_reconcile_and_unexplained_detection():
    """T-RT00-10: cada fotograma tiene destino explicable."""
    c = FrameCounters()
    for _ in range(10):
        c.inc("frames_source_received")
        c.inc("frames_decoded")
        c.inc("frames_unique")
    c.inc("frames_selected", 8)
    c.inc("frames_replaced", 2)
    c.inc("frames_inference_started", 6)
    c.inc("frames_dropped", 2)
    c.inc("frames_inference_completed", 5)
    c.inc("frames_inference_failed", 1)
    c.inc("frames_published", 4)
    c.inc("frames_result_dropped", 1)
    c.inc("frames_failed", 1)
    c.inc("frames_inference_failed", 0)
    rec = c.reconcile(inference_inflight=0)
    assert rec["ok"], rec
    assert rec["unexplained"] == 0
    assert c.check_failed_sum()
    bad = FrameCounters()
    bad.inc("frames_source_received", 5)
    bad.inc("frames_unique", 3)
    rep = bad.reconcile()
    assert not rep["ok"] and rep["unexplained"] > 0


def test_summarize_percentiles_and_invalid_samples():
    """T-RT09-01 / T-RT09-02."""
    values = list(range(1, 101))
    s = summarize(values, budget=50)
    assert s["n"] == 100
    assert s["p50"] == percentile([float(v) for v in values], 50)
    assert s["p95"] == 95 and s["p99"] == 99 and s["max"] == 100
    assert s["out_of_budget"] == 50 and s["out_of_budget_fraction"] == 0.5
    dirty = summarize([None, float("nan"), float("inf"), -5, "x", True, 10.0])
    assert dirty["n"] == 1
    assert dirty["ignored_invalid"] >= 4
    assert dirty["ignored_negative"] == 1
    empty = summarize([])
    assert empty["n"] == 0 and empty["p95"] is None  # nunca 0 como sustituto


def test_series_windows_and_trend():
    ts = TimeSeries(short_s=2.0, recent_s=10.0)
    for i in range(60):
        ts.add(i * 100_000, 10.0 + i * 0.5)  # crece 0.5 ms cada 100 ms
    w = ts.all_windows(6_000_000)
    assert w["short"]["n"] > 0 and w["recent"]["n"] > w["short"]["n"]
    assert w["cumulative"]["trend_per_s"] > 1.0
    slope = slope_per_s([1, 2, 3, 4], [0, 1_000_000, 2_000_000, 3_000_000])
    assert slope == pytest.approx(1.0, abs=1e-6)
    assert slope_per_s([1, 2]) is None


def _snapshot(**over):
    base = {
        "profile": {"max_p95_ms": 100.0, "min_input_fps": 20.0, "min_perception_fps": 20.0},
        "source": {"measured_fps": 30.0, "stalled": False, "timing_known": True},
        "processing": {"inference_p95_ms": 10.0, "perception_fps": 30.0, "saturation": False},
        "latency": {"internal": {"p95": 40.0, "trend_per_s": 0.0}, "accumulating": False},
        "coverage": {"state": "OK", "reason": ""},
        "synchronization": {"mismatches": 0},
        "resources": {"limited": False},
        "verdict": {"satisfied": True, "reasons": []},
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = {**base[k], **v}
        else:
            base[k] = v
    return base


def test_diagnose_confirmed_vs_suspected_and_codes():
    assert diagnose(_snapshot()) == []
    d = diagnose(_snapshot(source={"measured_fps": 1.5}))
    assert [x.code for x in d] == ["SOURCE_FPS_TOO_LOW"]
    assert d[0].confirmed
    d2 = diagnose(_snapshot(source={"timing_known": False}))
    assert "SOURCE_TIMING_UNKNOWN" in [x.code for x in d2]
    d3 = diagnose(_snapshot(processing={"inference_p95_ms": 70.0}))
    assert d3 and d3[0].code == "INFERENCE_TOO_SLOW" and not d3[0].confirmed
    d4 = diagnose(_snapshot(latency={"internal": {"p95": 500.0, "trend_per_s": 40.0},
                                     "accumulating": True}))
    assert "LATENCY_ACCUMULATING" in [x.code for x in d4]
    d5 = diagnose(_snapshot(synchronization={"mismatches": 3}))
    assert "FRAME_RESULT_MISMATCH" in [x.code for x in d5]
    d6 = diagnose(_snapshot(verdict={"satisfied": False, "reasons": ["p95_ms_over_budget"]}))
    assert "PROFILE_NOT_SATISFIED" in [x.code for x in d6]


def test_constant_high_latency_is_not_accumulation_and_peak_is_distinguished():
    """T-RT09-08 / T-RT09-09 / T-RT09-10."""
    constant = TimeSeries(short_s=2.0, recent_s=10.0)
    for i in range(40):
        constant.add(i * 100_000, 1000.0)
    w = constant.all_windows(4_000_000)
    assert w["cumulative"]["p95"] == 1000.0
    assert (w["cumulative"]["trend_per_s"] or 0.0) == pytest.approx(0.0, abs=0.01)
    growing = TimeSeries(short_s=2.0, recent_s=10.0)
    for i in range(40):
        growing.add(i * 100_000, 20.0 + i * 12.0)
    wg = growing.all_windows(4_000_000)
    assert (wg["cumulative"]["trend_per_s"] or 0) > 5.0
    peak = TimeSeries(short_s=2.0, recent_s=10.0)
    for i in range(40):
        peak.add(i * 100_000, 30.0 if i != 25 else 500.0)
    wp = peak.all_windows(4_000_000)
    assert wp["recent"]["max"] == 500.0
    assert abs((wp["cumulative"]["trend_per_s"] or 0.0)) < 5.0
