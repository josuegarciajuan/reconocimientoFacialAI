"""LAB02.4: análisis de latencia física→pantalla con oráculo sintético (sin medición física)."""
import pytest

from josvision_lab.lab02.latency import analyze_latency, percentile_nearest_rank


def test_percentiles_oracle_literals():
    # 10 eventos con latencias 10..100 ms
    pairs = [(i * 1_000_000, i * 1_000_000 + (i + 1) * 10_000) for i in range(10)]
    r = analyze_latency(pairs, expected_events=10)
    assert r["n"] == 10 and r["lost"] == 0
    assert r["min_us"] == 10_000
    assert r["p50_us"] == 50_000
    assert r["p95_us"] == 100_000
    assert r["max_us"] == 100_000
    assert r["increasing"] is True      # latencias crecientes en el tiempo


def test_constant_delay_not_increasing_and_lost_events_reported():
    pairs = [(i * 200_000, i * 200_000 + 55_000) for i in range(10)]
    r = analyze_latency(pairs, expected_events=12)
    assert r["lost"] == 2
    assert r["p50_us"] == 55_000 and r["p95_us"] == 55_000 and r["max_us"] == 55_000
    assert abs(r["slope_us_per_s"]) < 1e-6
    assert r["increasing"] is False


def test_increasing_delay_slope_detected():
    pairs = [(i * 1_000_000, i * 1_000_000 + 40_000 + i * 1_000) for i in range(20)]
    r = analyze_latency(pairs)
    assert abs(r["slope_us_per_s"] - 1_000.0) < 1e-3
    assert r["drift_over_span_us"] == pytest.approx(19_000.0, abs=1.0)
    assert r["increasing"] is True


def test_empty_and_percentile_edges():
    r = analyze_latency([])
    assert r["n"] == 0 and r["p50_us"] is None and r["p95_us"] is None and r["max_us"] is None
    assert r["increasing"] is False
    vals = sorted([10, 20, 30])
    assert percentile_nearest_rank(vals, 0.5) == 20.0
    assert percentile_nearest_rank(vals, 0.95) == 30.0
    with pytest.raises(ValueError):
        percentile_nearest_rank(vals, 0.0)
