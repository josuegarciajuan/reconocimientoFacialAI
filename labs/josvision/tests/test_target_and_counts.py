"""Tercer consumidor (diana), recuentos 1/2/3 consumidores, reproducción sin proveedor (T10, T11)."""
import json
import os
import subprocess
import sys

import pytest

from josvision import RunReader
from josvision_lab import scenarios as sc
from josvision_lab.compare import compare_runs
from josvision_lab.consumers import PaddleConsumer, StillnessConsumer
from josvision_lab.fingerprint import tree_fingerprint
from josvision_lab.runner import make_session, run_scenario
from josvision_lab.synthetic import SyntheticArmSource
from helpers import load_target_module

T = load_target_module()


def run_with(tmp_path, spec, consumers, run_id="r"):
    return run_scenario(spec, str(tmp_path), run_id, consumers=consumers, with_report=False)


def test_T11_activations_exact(tmp_path):
    r = run_with(tmp_path, sc.t11_target(), [T.TargetZoneConsumer()])
    acts = r["consumers"][0].activations
    assert [a["t_us"] for a in acts] == [1_100_000, 2_200_000]            # ni 450 ms, ni 500 ms interrumpidos
    assert [a["since_us"] for a in acts] == [600_000, 1_700_000]
    assert not any(t < 1_100_000 for t in [a["t_us"] for a in acts])        # sin activación prematura


def test_T11_hidden_time_is_not_accumulated(tmp_path):
    r = run_with(tmp_path, sc.t11_target_hidden(), [T.TargetZoneConsumer()])
    acts = r["consumers"][0].activations
    assert [a["t_us"] for a in acts] == [1_500_000, 2_200_000]            # el contador reinicia tras la ocultación (900–1000)
    assert any(why == "no_usable_wrist" for _, why in r["consumers"][0].resets)


def test_T11_dwell_boundaries_and_rearm_policy():
    # permanencia prolongada: una sola activación hasta salir y reentrar
    from josvision_lab.synthetic import ScenarioSpec, Seg
    spec = ScenarioSpec(name="x", duration_ms=5000, segs=(Seg("right", 0, 2500, level=0.4, x=0.7), Seg("right", 2500, 2600, level=0.4, x=0.95),
                                                           Seg("right", 2600, 5100, level=0.4, x=0.7)))
    cons = T.TargetZoneConsumer()
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        rr = run_scenario(spec, d, "x", consumers=[cons], with_report=False)
    assert [a["t_us"] for a in cons.activations] == [500_000, 3_100_000]


def test_counts_with_1_2_3_consumers_source_and_shared_stage_run_once(tmp_path):
    spec = sc.t01_right()
    rows = []
    for n, cs in ((1, [PaddleConsumer()]), (2, [PaddleConsumer(), StillnessConsumer()]),
                  (3, [PaddleConsumer(), StillnessConsumer(), T.TargetZoneConsumer()])):
        caps = ("observations", "arm.metrics") if n >= 2 else ("observations",)
        source = SyntheticArmSource(spec)
        s = make_session("c", cs, capabilities=caps)
        for c in cs:
            assert s.add_consumer(c).available
        s.run(source)
        d = s.summary()
        rows.append((n, source.produced, d["stage_calls"]["arm.metrics"], d["admitted"]))
    assert rows == [(1, 641, 0, 641), (2, 641, 641, 641), (3, 641, 641, 641)]


def test_adding_third_consumer_does_not_change_the_other_two(tmp_path):
    base = run_with(tmp_path / "a", sc.t11_target(), [PaddleConsumer(), StillnessConsumer()])
    ext = run_with(tmp_path / "b", sc.t11_target(), [PaddleConsumer(), StillnessConsumer(), T.TargetZoneConsumer()])
    for n in ("paddle", "stillness"):
        a = json.load(open(os.path.join(base["run_dir"], "consumers", n + ".json")))
        b = json.load(open(os.path.join(ext["run_dir"], "consumers", n + ".json")))
        assert a == b
    assert open(os.path.join(base["run_dir"], "samples.jsonl")).read() == open(os.path.join(ext["run_dir"], "samples.jsonl")).read()


def test_consumers_are_independently_removable(tmp_path):
    cs = [PaddleConsumer(), StillnessConsumer()]
    s = make_session("c", cs)
    for c in cs:
        s.add_consumer(c)
    it = iter(SyntheticArmSource(sc.t01_right()))
    for _ in range(100):
        s.ingest(next(it))
    s.remove_consumer("stillness")
    for _ in range(100):
        s.ingest(next(it))
    assert len(cs[0].trajectory) == 200 and len(cs[1].series) == 100


def test_package_is_not_modified_by_adding_consumer():
    import josvision
    pkg = os.path.dirname(josvision.__file__)
    before = tree_fingerprint(pkg)
    T.TargetZoneConsumer()
    after = tree_fingerprint(pkg)
    assert before == after


def _py(args, env_extra=None, cwd=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable] + args, capture_output=True, text=True, env=env, cwd=cwd)


def test_T10_replay_in_new_process_without_provider_equals_original(tmp_path):
    orig = run_scenario(sc.t02_both_staggered(), str(tmp_path), "orig")
    p = _py(["-m", "josvision_lab", "replay", "--run-dir", orig["run_dir"], "--out", str(tmp_path), "--run-id", "rep"],
            {"JOSVISION_FORBID_PROVIDER": "1"})
    assert p.returncode == 0, p.stderr
    assert compare_runs(orig["run_dir"], str(tmp_path / "rep")) == []
    # y el guardián funciona: instanciar el proveedor con la variable activa falla
    q = _py(["-c", "from josvision_lab.synthetic import SyntheticArmSource; from josvision_lab import scenarios as s; SyntheticArmSource(s.t01_right())"],
            {"JOSVISION_FORBID_PROVIDER": "1"})
    assert q.returncode != 0 and "prohibido" in q.stderr


def test_comparator_detects_deliberate_discrepancy(tmp_path):
    orig = run_scenario(sc.t01_right(), str(tmp_path), "orig", with_report=False)
    from josvision_lab.runner import replay_run
    rep = replay_run(orig["run_dir"], str(tmp_path), "rep", with_report=False)
    assert compare_runs(orig["run_dir"], rep["run_dir"]) == []
    pj = os.path.join(rep["run_dir"], "consumers", "paddle.json")
    d = json.load(open(pj))
    d["trajectory"][100][1] = 0.123456
    json.dump(d, open(pj, "w"))
    diffs = compare_runs(orig["run_dir"], rep["run_dir"])
    assert diffs and "paddle.json" in diffs[0] and "trajectory[100][1]" in diffs[0]
    pe = os.path.join(rep["run_dir"], "diagnostics.json")
    dd = json.load(open(pe)); dd["admitted"] += 1; json.dump(dd, open(pe, "w"))
    assert any("diagnostics.admitted" in x for x in compare_runs(orig["run_dir"], rep["run_dir"]))


def test_replay_with_artificial_delay_is_a_different_run(tmp_path):
    from josvision_lab.runner import replay_run
    orig = run_scenario(sc.t01_right(), str(tmp_path), "orig", with_report=False)
    rep = replay_run(orig["run_dir"], str(tmp_path), "slow", ttl_us=1, with_report=False)   # experimento marcado en config
    assert RunReader(rep["run_dir"]).manifest["mode"] == "replay"
    assert compare_runs(orig["run_dir"], rep["run_dir"]) != []
