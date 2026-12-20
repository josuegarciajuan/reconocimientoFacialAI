"""Casos T01–T14 de LAB00. Los valores esperados son literales escritos de antemano (oráculo humano)
o los calcula ``reference_for`` a partir de las declaraciones del escenario (nunca del analizador)."""
import dataclasses
import json
import os
import pytest

from josvision import RunReader, summarize_gestures
from josvision_lab import scenarios as sc
from josvision_lab.compare import compare_to_reference
from josvision_lab.consumers import PaddleConsumer, StillnessConsumer
from josvision_lab.runner import run_scenario
from josvision_lab.synthetic import ScenarioSpec, Seg, SyntheticArmSource
from helpers import arm_eps, episodes


def run(tmp_path, spec, **kw):
    return run_scenario(spec, str(tmp_path), "r", **kw)


def state_at(changes, t_ms):
    cur = None
    for t, st, why in changes:
        if t <= t_ms * 1000:
            cur = (st, why)
    return cur


# ---- T01 -------------------------------------------------------------------------------------
def test_T01_single_episode_with_exact_times(tmp_path):
    r = run(tmp_path, sc.t01_right())
    eps = arm_eps(r["run_dir"])
    assert len(eps) == 1
    e = eps[0]
    assert (e["side"], e["start"], e["confirmed"], e["end"], e["closed"]) == ("right", 1000, 1150, 31000, 31200)
    assert e["end"] - e["start"] == 30000 and e["start_obs"] and e["end_obs"] and e["reason"] == "released"
    assert compare_to_reference(r["run_dir"], sc.t01_right()) == []
    # la quietud se recupera con la mano arriba y el episodio abierto (independencia de los dos estados)
    still = next(c for c in r["consumers"] if c.name == "stillness")
    assert state_at(still.changes, 15000)[0] == "still"
    assert e["start"] <= 15000 < e["end"]


def test_T01_events_reference_prev_start_confirm_end_close(tmp_path):
    r = run(tmp_path, sc.t01_right())
    evs = list(RunReader(r["run_dir"]).iter_events())
    c, x = evs
    assert c.refs["prev"] == "synthetic-cam-0:g0:19" and c.refs["start"].endswith(":20")
    assert c.refs["confirm"].endswith(":23") and x.refs["end"].endswith(":620") and x.refs["close"].endswith(":624")
    assert c.rule["version"] == "arms-1" and c.rule["params"]["min_raise_us"] == 150000


# ---- T02 -------------------------------------------------------------------------------------
def test_T02_left_and_both(tmp_path):
    left = run(tmp_path / "a", sc.t02_left())
    assert [(e["type"], e["side"]) for e in episodes(left["run_dir"])] == [("arm.raised", "left")]
    assert compare_to_reference(left["run_dir"], sc.t02_left()) == []
    both = run(tmp_path / "b", sc.t02_both())
    g = summarize_gestures(list(RunReader(both["run_dir"]).iter_events()))
    assert len(g) == 1 and g[0]["type"] == "arms.raised_both"
    assert (g[0]["start_us"], g[0]["confirmed_at_us"], g[0]["end_us"], g[0]["closed_at_us"]) == (1_000_000, 1_150_000, 31_000_000, 31_200_000)
    assert len(arm_eps(both["run_dir"])) == 2           # los episodios por brazo existen, pero no cuentan aparte
    assert compare_to_reference(both["run_dir"], sc.t02_both()) == []


def test_T02_staggered_both_counts_once_and_transitions_are_not_gestures(tmp_path):
    r = run(tmp_path, sc.t02_both_staggered())
    g = summarize_gestures(list(RunReader(r["run_dir"]).iter_events()))
    assert [x["type"] for x in g] == ["arms.raised_both"]
    assert (g[0]["start_us"], g[0]["confirmed_at_us"], g[0]["end_us"], g[0]["closed_at_us"]) == (3_000_000, 3_150_000, 8_000_000, 8_200_000)
    assert compare_to_reference(r["run_dir"], sc.t02_both_staggered()) == []


# ---- T03 / T04 -------------------------------------------------------------------------------
@pytest.mark.parametrize("factory", [sc.t03_below_shoulder, sc.t03_neutral_band])
def test_T03_no_elevation_but_movement_reported_separately(tmp_path, factory):
    r = run(tmp_path, factory())
    assert r["summary"]["events_emitted"] == 0
    still = next(c for c in r["consumers"] if c.name == "stillness")
    moving = [s for s in still.series if s[1] is not None and s[1] > 0.15]
    assert moving, "el movimiento debe medirse aunque no haya elevación"


def test_T04_blip_100ms_confirms_nothing(tmp_path):
    r = run(tmp_path, sc.t04_blip())
    assert r["summary"]["events_emitted"] == 0


# ---- T05 -------------------------------------------------------------------------------------
def test_T05_hidden_wrist_interrupts_without_inferred_descent(tmp_path):
    r = run(tmp_path, sc.t05_hidden_wrist())
    first, second = arm_eps(r["run_dir"])
    assert (first["start"], first["confirmed"], first["end"], first["end_obs"], first["reason"]) == (1000, 1150, None, False, "signal_lost")
    assert first["last"] == 4950 and first["closed"] == 5250        # detectado al superar max_gap (250 ms)
    # recuperación: exige muestras válidas nuevas; el brazo ya estaba alto, no se conoce su inicio
    assert (second["start"], second["start_obs"], second["confirmed"]) == (8000, False, 8150)
    assert (second["end"], second["closed"], second["reason"]) == (20000, 20200, "released")
    pad = next(c for c in r["consumers"] if c.name == "paddle")
    assert state_at(pad.changes, 6000) == ("suspended", "wrist_not_visible") and state_at(pad.changes, 9000)[0] == "active"


def test_T05_gap_without_samples_is_closed_by_the_clock_not_by_a_new_frame(tmp_path):
    from josvision import Session, SessionConfig, VirtualClock
    spec = sc.t05_gap()
    s = Session(SessionConfig(session_id=spec.session_id, capabilities=("observations", "arm.metrics", "arm.episodes")),
                VirtualClock("virtual:main"))
    for o in SyntheticArmSource(spec):
        if o.t_origin_us >= 5_000_000:
            break
        s.ingest(o)
    assert [e.phase for e in s.recent_events()] == ["confirmed"]
    s.advance_clock(5_300_000)                        # la fuente está muda; avanza solo el reloj
    ev = s.recent_events()[-1]
    assert (ev.phase, ev.closure_reason, ev.end_us, ev.last_observed_us, ev.at_us) == ("closed", "signal_lost", None, 4_950_000, 5_300_000)
    assert s.state("synthetic-cam-0").validity == "expired"


# ---- T06 -------------------------------------------------------------------------------------
def test_T06_partial_intervals_are_marked(tmp_path):
    a = arm_eps(run(tmp_path / "a", sc.t06_already_up())["run_dir"])[0]
    assert (a["start"], a["start_obs"], a["confirmed"], a["end"], a["closed"], a["end_obs"]) == (0, False, 150, 5000, 5200, True)
    b = arm_eps(run(tmp_path / "b", sc.t06_stream_ends_up())["run_dir"])[0]
    assert (b["start"], b["start_obs"], b["end"], b["end_obs"], b["reason"], b["last"]) == (3000, True, None, False, "stream_end", 8000)
    c = arm_eps(run(tmp_path / "c", sc.t06_subject_vanishes())["run_dir"])[0]
    assert (c["end"], c["end_obs"], c["reason"], c["last"], c["closed"]) == (None, False, "subject_lost", 3950, 4000)


def test_T06_empty_scene_has_no_events_and_no_false_stillness(tmp_path):
    r = run(tmp_path, sc.t06_empty_scene())
    assert r["summary"]["events_emitted"] == 0
    assert r["session"].state("synthetic-cam-0").validity == "degraded"
    pad = next(c for c in r["consumers"] if c.name == "paddle")
    assert pad.state == "suspended" and pad.reason == "no_subject" and pad.trajectory == []
    still = next(c for c in r["consumers"] if c.name == "stillness")
    assert still.state == "unevaluated"


# ---- T07 -------------------------------------------------------------------------------------
def test_T07_duplicated_delivery_is_not_a_second_sample(tmp_path):
    base = sc.t01_right()
    dup = dataclasses.replace(base, duplicates=(500, 1000, 15000))
    a, b = run(tmp_path / "a", base), run(tmp_path / "b", dup)
    assert b["summary"]["duplicates_identical"] == 3 and b["summary"]["admitted"] == a["summary"]["admitted"]
    assert arm_eps(a["run_dir"]) == arm_eps(b["run_dir"])


# ---- T08 -------------------------------------------------------------------------------------
@pytest.mark.parametrize("rate,jitter", [(10, 0), (20, 0), (30, 0), (20, 12), (25, 15)])
def test_T08_rate_and_cadence_do_not_change_what_happened(tmp_path, rate, jitter):
    r = run(tmp_path, sc.t08_rate(rate, jitter))
    (e,) = arm_eps(r["run_dir"])
    period = 1000.0 / rate + jitter
    assert e["side"] == "right" and e["start_obs"] and e["end_obs"]
    assert 2000 <= e["start"] <= 2000 + period and 9000 <= e["end"] <= 9000 + period
    assert 150 <= e["confirmed"] - e["start"] <= 150 + period


# ---- T09 -------------------------------------------------------------------------------------
def test_T09_failing_consumer_is_visible_and_healthy_ones_keep_all_samples(tmp_path):
    from josvision import Consumer

    class Bad(Consumer):
        name, needs = "bad", ("observations",)
        def __init__(self): self.n, self.closed = 0, False
        def on_sample(self, o, ctx):
            self.n += 1
            if self.n == 5: raise ValueError("fallo simulado")
        def close(self, s): self.closed = True

    bad = Bad()
    r = run(tmp_path, sc.t01_right(), consumers=[PaddleConsumer(), StillnessConsumer(), bad])
    d = r["summary"]
    assert d["consumer_errors"][0]["consumer"] == "bad" and bad.closed and bad.n == 5
    assert d["consumers"]["paddle"]["delivered"] == d["admitted"] == 641 and d["consumers"]["stillness"]["delivered"] == 641
    assert len(arm_eps(r["run_dir"])) == 1


# ---- T12 -------------------------------------------------------------------------------------
def test_T12_delay_within_validity_is_semantically_equivalent(tmp_path):
    a = run(tmp_path / "a", sc.t01_right())
    b = run(tmp_path / "b", sc.t12_delayed(200.0))
    assert arm_eps(a["run_dir"]) == arm_eps(b["run_dir"]) and b["summary"]["stale"] == 0
    c = run(tmp_path / "c", sc.t12_delayed(300.0))                   # edad exactamente 300 ms: válida
    assert arm_eps(c["run_dir"]) == arm_eps(a["run_dir"])


def test_T12_expired_data_abstains_explicitly(tmp_path):
    r = run(tmp_path, sc.t12_delayed(350.0))
    d = r["summary"]
    assert d["admitted"] == 0 and d["stale"] == 641 and d["events_emitted"] == 0
    pad = next(c for c in r["consumers"] if c.name == "paddle")
    assert pad.state == "suspended" and pad.reason == "stale_on_arrival" and pad.trajectory == []
    assert r["session"].state("synthetic-cam-0").validity == "none"


# ---- T13 -------------------------------------------------------------------------------------
def test_T13_long_series_bounded_memory_and_clean_next_session(tmp_path):
    spec = sc.t13_long(300)
    r = run(tmp_path, spec, with_report=False)
    d = r["summary"]
    assert d["admitted"] == 6001 and d["window_max_samples"] <= 256
    assert compare_to_reference(r["run_dir"], spec) == []
    r2 = run_scenario(spec, str(tmp_path), "r2", with_report=False)
    assert r2["summary"]["events_emitted"] == d["events_emitted"]    # nueva sesión: mismo resultado, sin arrastre


# ---- oclusión parcial / escala -----------------------------------------------------------------
def test_one_shoulder_lost_keeps_wrist_consumer_alive_and_declares_scale_loss(tmp_path):
    r = run(tmp_path, sc.shoulder_lost())
    pad = next(c for c in r["consumers"] if c.name == "paddle")
    assert pad.state == "active" and pad.changes == [[0, "active", ""]]       # nunca suspendida
    still = next(c for c in r["consumers"] if c.name == "stillness")
    assert state_at(still.changes, 5000) == ("unevaluated", "shoulder_missing") and state_at(still.changes, 9000)[0] != "unevaluated"
    eps = arm_eps(r["run_dir"])
    assert eps[0]["reason"] == "signal_lost" and eps[0]["end"] is None          # sin escala no se afirma ni descenso ni continuidad
    assert eps[1]["start_obs"] is False


@pytest.mark.parametrize("factory", [sc.variant_rect_frame, sc.variant_irregular])
def test_variants_match_independent_oracle_when_clean(tmp_path, factory):
    spec = factory()
    r = run(tmp_path, spec)
    assert compare_to_reference(r["run_dir"], spec) == []


def test_determinism_same_seed_same_logical_samples():
    spec = sc.variant_irregular()
    a = [o.to_dict() for o in SyntheticArmSource(spec)]
    b = [o.to_dict() for o in SyntheticArmSource(spec)]
    c = [o.to_dict() for o in SyntheticArmSource(dataclasses.replace(spec, seed=spec.seed + 1))]
    assert a == b and a != c


def test_source_input_contains_only_measurements():
    o = next(iter(SyntheticArmSource(sc.t01_right())))
    blob = json.dumps(o.to_dict())
    assert "T01" not in blob and "derecha" not in blob and "scenario" not in blob
