import json, os
import pytest
from josvision import (ContractError, IncompleteRunError, Observation, RunReader, RunReplaySource, RunWriter,
                       Session, SessionConfig, UnsupportedVersion, VirtualClock, IterableSource)

CLK = "virtual:main"


def o(seq, t_ms, y=0.7):
    j = {"left_shoulder": {"x": 0.65, "y": 0.4, "visible": True, "q": 0.9},
         "right_shoulder": {"x": 0.35, "y": 0.4, "visible": True, "q": 0.9},
         "right_wrist": {"x": 0.33, "y": y, "visible": True, "q": 0.9}}
    return Observation(obs_id=f"o{seq}", seq=seq, session_id="s", source_id="cam", generation=0, track_id="t",
                       kind="body.pose2d", origin="synthetic", nature="observed", t_origin_us=t_ms * 1000, clock=CLK,
                       t_err_us=0, frame="image_norm", frame_size=(1000, 1000), data={"joints": j},
                       t_recv_us=t_ms * 1000, recv_clock=CLK)


def write_run(tmp, n=30, run_id="r1", finish=True):
    w = RunWriter(str(tmp), run_id, {"mode": "normal", "source": {"origin": "synthetic"}})
    s = Session(SessionConfig(session_id="s", profile="lab.arms", capabilities=("observations", "arm.metrics", "arm.episodes")),
                VirtualClock(CLK), w)
    for i in range(n):
        s.ingest(o(i, i * 50, y=0.2 if 5 <= i < 20 else 0.7))
    if finish:
        s.close()
    else:
        w.abandon()
    return w.dir


def test_roundtrip_disk_and_replay_source(tmp_path):
    d = write_run(tmp_path)
    r = RunReader(d)
    assert r.manifest["status"] == "complete" and r.manifest["files"]["samples.jsonl"]["lines"] == 30
    assert [x.obs_id for x in r.iter_samples()] == [f"o{i}" for i in range(30)]
    evs = list(r.iter_events())
    assert [e.phase for e in evs] == ["confirmed", "closed"]
    assert [x.obs_id for x in RunReplaySource(d)] == [f"o{i}" for i in range(30)]


def test_never_overwrites_an_existing_run(tmp_path):
    write_run(tmp_path)
    with pytest.raises(FileExistsError):
        RunWriter(str(tmp_path), "r1", {})


def test_interrupted_write_is_not_a_valid_run(tmp_path):
    d = write_run(tmp_path, finish=False)
    with pytest.raises(IncompleteRunError) as e:
        RunReader(d)
    assert e.value.code == "not_complete"
    RunReader(d, require_complete=False)       # inspección explícita permitida


def test_session_failure_marks_manifest_interrupted(tmp_path):
    w = RunWriter(str(tmp_path), "bad", {})
    s = Session(SessionConfig(session_id="s", capabilities=("observations",)), VirtualClock(CLK), w)
    def gen():
        yield o(0, 0); raise RuntimeError("x")
    with pytest.raises(RuntimeError):
        s.run(IterableSource("cam", gen()))
    m = json.load(open(os.path.join(w.dir, "manifest.json")))
    assert m["status"] == "interrupted" and m["close_reason"] == "error:RuntimeError"
    with pytest.raises(IncompleteRunError):
        RunReader(w.dir)


def test_tampered_or_truncated_files_detected(tmp_path):
    d = write_run(tmp_path)
    p = os.path.join(d, "samples.jsonl")
    data = open(p, "rb").read()
    open(p, "wb").write(data.replace(b"0.2", b"0.3", 1))
    with pytest.raises(IncompleteRunError) as e:
        RunReader(d)
    assert e.value.code == "checksum_mismatch"
    open(p, "wb").write(data[: len(data) // 2])
    with pytest.raises(IncompleteRunError):
        RunReader(d)


def test_invalid_json_and_nonfinite_lines_fail_with_location(tmp_path):
    d = write_run(tmp_path)
    r = RunReader(d, require_complete=False)
    p = os.path.join(d, "samples.jsonl")
    lines = open(p).read().splitlines()
    lines[2] = lines[2][:40]                                   # JSON truncado
    open(p, "w").write("\n".join(lines) + "\n")
    with pytest.raises(ContractError) as e:
        list(r.iter_samples())
    assert "samples.jsonl:3" in str(e.value) and e.value.code == "invalid_json"
    lines[2] = lines[2].split('"data"')[0] + '"data":{"joints":{"nose":{"x":NaN,"y":0,"visible":true,"q":1}}}}'
    open(p, "w").write("\n".join(lines) + "\n")
    with pytest.raises(ContractError) as e2:
        list(r.iter_samples())
    assert e2.value.code == "non_finite_number"


def test_incompatible_versions_rejected(tmp_path):
    d = write_run(tmp_path)
    mp = os.path.join(d, "manifest.json")
    m = json.load(open(mp)); m["format"] = "josvision.run/2"; json.dump(m, open(mp, "w"))
    with pytest.raises(UnsupportedVersion):
        RunReader(d)
    m["format"] = "otra.cosa/1"; json.dump(m, open(mp, "w"))
    with pytest.raises(ContractError) as e:
        RunReader(d)
    assert e.value.code == "bad_format"
    os.remove(mp)
    with pytest.raises(IncompleteRunError):
        RunReader(d)


def test_bad_run_id_and_aux_path_escape(tmp_path):
    with pytest.raises(ContractError):
        RunWriter(str(tmp_path), "../x", {})
    w = RunWriter(str(tmp_path), "ok", {})
    with pytest.raises(ContractError):
        w.write_aux("../evil.json", {"a": 1})
    w.abandon()


def test_long_session_window_bounded_and_writer_incremental(tmp_path):
    w = RunWriter(str(tmp_path), "long", {})
    s = Session(SessionConfig(session_id="s", capabilities=("observations", "arm.metrics", "arm.episodes")), VirtualClock(CLK), w)
    peak = 0
    for i in range(6000):
        s.ingest(o(i, i * 50, y=0.2 if (i // 200) % 2 else 0.7))
        peak = max(peak, s.summary()["window_max_samples"])
    assert peak <= 256                      # ventana acotada por muestras
    assert not any(isinstance(v, (list, dict, set)) and len(v) > 1000 for v in vars(w).values())
    s.close()
    assert RunReader(w.dir).manifest["files"]["samples.jsonl"]["lines"] == 6000
    s2 = Session(SessionConfig(session_id="s", capabilities=("observations", "arm.metrics")), VirtualClock(CLK))
    assert s2.summary()["window_max_samples"] == 0       # la siguiente sesión arranca limpia
