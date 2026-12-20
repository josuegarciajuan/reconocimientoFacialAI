"""LAB02.3: filtros de la pala con oráculo analítico y consumidor que se suspende sin dato fiable."""
import importlib.util
import math
import os
import statistics

from josvision import Session, VirtualClock
from josvision_lab.lab02.filters import (DirectFilter, EmaFilter, OneEuroFilter, ema_alpha_for_cutoff,
                                         ema_step_crossing_samples, ema_step_delay_us, step_response)
from josvision_lab.scenarios import CATALOG
from josvision_lab.synthetic import CLOCK, ScenarioSpec, Seg, SyntheticArmSource
from josvision_lab.runner import make_session

HERE = os.path.dirname(os.path.abspath(__file__))
PONG = os.path.join(HERE, "..", "demos", "pong", "pong_demo.py")
PERIOD = 33_333


def load_pong():
    spec = importlib.util.spec_from_file_location("pong_demo", PONG)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _step(step_index=10, n=60):
    times = [i * PERIOD for i in range(n)]
    step_t = step_index * PERIOD
    values = [0.0 if t < step_t else 1.0 for t in times]
    return times, values, step_t


def test_direct_filter_has_zero_delay():
    times, values, step_t = _step()
    r = step_response(times, values, DirectFilter(), step_t, 1.0, 0.5)
    assert r["delay_us"] == 0 and r["crossed"] is True


def test_ema_matches_analytic_oracle():
    times, values, step_t = _step()
    alpha = 0.2
    r = step_response(times, values, EmaFilter(alpha), step_t, 1.0, 0.5)
    k = ema_step_crossing_samples(alpha, 0.5)
    assert k == math.ceil(math.log(0.5) / math.log(1 - alpha) - 1e-12)
    assert r["delay_us"] == ema_step_delay_us(alpha, PERIOD, 0.5) == (k - 1) * PERIOD
    # además, la salida coincide con 1-(1-alpha)^j en las muestras tras el escalón
    start = 10
    for j in range(1, 8):
        assert abs(r["outputs"][start + j - 1] - (1 - (1 - alpha) ** j)) < 1e-9


def test_one_euro_beta_zero_equals_ema_with_cutoff_alpha():
    times, values, step_t = _step()
    cutoff = 2.0
    alpha = ema_alpha_for_cutoff(cutoff, PERIOD)
    r_oe = step_response(times, values, OneEuroFilter(min_cutoff=cutoff, beta=0.0), step_t, 1.0, 0.5)
    r_ema = step_response(times, values, EmaFilter(alpha), step_t, 1.0, 0.5)
    assert r_oe["delay_us"] == r_ema["delay_us"] == ema_step_delay_us(alpha, PERIOD, 0.5)
    for a, b in zip(r_oe["outputs"], r_ema["outputs"]):
        assert abs(a - b) < 1e-9


def test_one_euro_reduces_noise_on_oscillating_signal():
    n = 200
    times = [i * PERIOD for i in range(n)]
    raw = [0.5 + 0.25 * (1 if i % 2 else -1) for i in range(n)]
    f = OneEuroFilter(min_cutoff=1.0, beta=0.0)
    out = [f.step(v, t) for v, t in zip(raw, times)]
    assert statistics.pstdev(out[10:]) < statistics.pstdev(raw[10:]) / 5.0


def test_filtered_paddle_suspends_without_keeping_last_value():
    pong = load_pong()
    cons = pong.FilteredPaddleConsumer(EmaFilter(0.5), side="right", name="paddle")
    # Escenario real del laboratorio sintético con muñeca oculta entre 5 y 8 s
    spec = CATALOG["T05-hidden"]()
    session = make_session("lab02-pong", [cons], profile="lab.minimal", capabilities=("observations",))
    assert session.add_consumer(cons).available
    session.run(SyntheticArmSource(spec))
    res = cons.result()
    assert res["filter"] == "ema"
    assert res["final_state"] == "active"
    # hay suspensión motivada durante la ocultación
    suspended = [c for c in res["state_changes"] if c[1] == "suspended"]
    assert any(c[2] == "wrist_not_visible" for c in suspended)
    # al suspender, paddle_pos se detiene y el registro no inventa valor filtrado
    hidden_records = [r for r in res["records"] if r["state"] == "suspended"]
    assert hidden_records and all(r["filtered"] is None for r in hidden_records)
    assert all(r["t_in_us"] >= 0 for r in res["records"])


def test_pong_demo_runs_all_filters_on_synthetic_scenario():
    pong = load_pong()
    for name in ("direct", "ema", "one_euro"):
        res = pong.run_demo(name, "T01")
        assert res["consumer"]["samples_used"] > 100
        assert res["consumer"]["final_state"] in ("active", "suspended", "no_data")
        assert res["consumer"]["scope"] == "identity_free_paddle_only"
