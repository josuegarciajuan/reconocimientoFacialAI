import pytest
from josvision import (Consumer, ContractError, Degradation, IterableSource, Observation, Session,
                       SessionClosedError, SessionConfig, VirtualClock)

CLK = "virtual:main"


def obs(seq, t_ms, *, recv_ms=None, oid=None, session="s", track="t0", clock=CLK, wrist_y=0.7, gen=0, status="ok"):
    j = {
        "left_shoulder": {"x": 0.65, "y": 0.4, "visible": True, "q": 0.9},
        "right_shoulder": {"x": 0.35, "y": 0.4, "visible": True, "q": 0.9},
        "right_wrist": {"x": 0.33, "y": wrist_y, "visible": True, "q": 0.9},
    }
    return Observation(obs_id=oid or f"o{seq}", seq=seq, session_id=session, source_id="cam", generation=gen,
                       track_id=track, kind="body.pose2d", origin="synthetic", nature="observed",
                       t_origin_us=t_ms * 1000, clock=clock, t_err_us=0, frame="image_norm",
                       frame_size=(1000, 1000), data={"joints": j if status == "ok" else {}},
                       status=status, t_recv_us=(recv_ms if recv_ms is not None else t_ms) * 1000, recv_clock=clock)


def session(caps=("observations",), **kw):
    return Session(SessionConfig(session_id="s", profile="lab.arms", capabilities=caps, **kw), VirtualClock(CLK))


class Rec(Consumer):
    def __init__(self, name="rec", needs=("observations",)):
        self.name, self.needs = name, needs
        self.seen, self.notices, self.closed = [], [], False

    def on_sample(self, o, ctx): self.seen.append(o.obs_id)
    def on_degraded(self, n): self.notices.append(n.reason)
    def close(self, summary): self.closed = True


def test_identical_duplicate_dropped_conflict_and_disorder_rejected():
    s = session(); c = Rec(); s.add_consumer(c)
    assert s.ingest(obs(0, 0)).status == "admitted"
    assert s.ingest(obs(0, 0)).status == "duplicate"
    r = s.ingest(obs(1, 50, oid="o0"))
    assert (r.status, r.code) == ("rejected", "conflicting_duplicate")
    assert s.ingest(obs(2, 100)).status == "admitted"
    assert s.ingest(obs(1, 50)).code == "out_of_order"
    assert s.ingest(obs(3, 90)).code == "time_regression"
    assert c.seen == ["o0", "o2"]
    d = s.summary()
    assert d["duplicates_identical"] == 1
    assert d["rejected"] == {"conflicting_duplicate": 1, "out_of_order": 1, "time_regression": 1}


def test_seq_gap_is_declared_not_filled():
    s = session(); c = Rec(); s.add_consumer(c)
    s.ingest(obs(0, 0)); s.ingest(obs(5, 250))
    assert s.summary()["seq_gaps"] == 1 and "seq_gap" in c.notices
    assert s.state("cam").continuity == "gap"


def test_same_local_track_id_in_two_sessions_is_isolated():
    s = session(); c = Rec(); s.add_consumer(c)
    s.ingest(obs(0, 0, session="A")); s.ingest(obs(0, 10, session="B", oid="o0"))
    # mismo obs_id y misma pista local pero distinta sesión de origen: no es duplicado
    assert c.seen == ["o0", "o0"] and s.summary()["duplicates_identical"] == 0


def test_reinit_does_not_contaminate_new_session_object():
    a = session(); a.ingest(obs(0, 0)); a.close()
    b = session(); assert b.state("cam").validity == "none"
    assert b.ingest(obs(0, 0)).status == "admitted"


def test_expiry_without_new_frame_and_boundary_inclusive():
    s = session(); c = Rec(); s.add_consumer(c)
    s.ingest(obs(0, 1000))
    s.advance_clock(1_000_000 + 300_000)           # edad exactamente 300 ms -> aún válida
    assert s.state("cam").validity == "valid" and c.notices == []
    s.advance_clock(1_000_000 + 300_001)
    st = s.state("cam")
    assert (st.validity, st.reason, st.age_us) == ("expired", "ttl_exceeded", 300_001)
    assert c.notices == ["expired"]
    s.advance_clock(1_000_000 + 400_000)
    assert c.notices == ["expired"]                 # se avisa una vez por transición


def test_state_query_does_not_refresh():
    s = session(); s.ingest(obs(0, 0))
    s.advance_clock(500_000)
    a = s.state("cam"); b = s.state("cam")
    assert a.validity == b.validity == "expired" and a.last_valid_obs_id == "o0" and a.age_us == 500_000


def test_stale_on_arrival_not_admitted_and_announced():
    s = session(); c = Rec(); s.add_consumer(c)
    r = s.ingest(obs(0, 0, recv_ms=350))
    assert (r.status, r.code) == ("stale", "stale_on_arrival") and c.seen == []
    assert c.notices == ["stale_on_arrival"] and s.summary()["admitted"] == 0
    assert s.ingest(obs(1, 100, recv_ms=400)).status == "admitted"   # edad 300 ms: válida


def test_incomparable_clock_never_valid():
    s = session(); s.ingest(obs(0, 0, clock="other-clock"))
    assert s.state("cam").validity == "clock_incomparable"


def test_capability_results_are_explicit():
    s = session(("observations",))
    assert s.capability("arm.metrics").reason == "not_requested_in_session"
    assert s.capability("telepathy").reason == "unknown_capability"
    res = s.add_consumer(Rec(needs=("observations", "arm.metrics")))
    assert not res.available and res.capability == "arm.metrics"
    s2 = Session(SessionConfig(session_id="s", profile="lab.minimal", capabilities=("observations", "arm.metrics")))
    assert s2.capability("arm.metrics").reason == "not_in_profile"
    assert s.summary()["consumers"] == {}


def test_only_requested_stages_run():
    s = session(("observations",)); s.ingest(obs(0, 0))
    assert s.summary()["stage_calls"]["arm.metrics"] == 0
    s2 = session(("observations", "arm.metrics")); s2.ingest(obs(0, 0))
    assert s2.summary()["stage_calls"]["arm.metrics"] == 1


def test_failing_consumer_is_isolated_and_retired():
    class Bad(Rec):
        def on_sample(self, o, ctx): raise RuntimeError("boom")
    s = session(); good = Rec("good"); bad = Bad("bad")
    s.add_consumer(good); s.add_consumer(bad)
    for i in range(3):
        s.ingest(obs(i, i * 50))
    s.close()
    d = s.summary()
    assert good.seen == ["o0", "o1", "o2"] and bad.closed and good.closed
    assert d["consumers"]["bad"]["active"] is False and d["consumers"]["bad"]["retired_reason"] == "error_in_on_sample"
    assert d["consumer_errors"][0]["consumer"] == "bad" and "boom" in d["consumer_errors"][0]["error"]
    assert d["consumers"]["bad"]["errors"] == 1 and d["consumers"]["bad"]["delivered"] == 1


def test_consumer_can_be_removed_without_affecting_others():
    s = session(); a, b = Rec("a"), Rec("b")
    s.add_consumer(a); s.add_consumer(b)
    s.ingest(obs(0, 0)); assert s.remove_consumer("a")
    s.ingest(obs(1, 50))
    assert a.seen == ["o0"] and a.closed and b.seen == ["o0", "o1"]


def test_run_releases_source_and_closes_even_on_failure():
    def boom():
        yield obs(0, 0)
        raise OSError("fuente rota")
    src = IterableSource("cam", boom())
    s = session(); c = Rec(); s.add_consumer(c)
    with pytest.raises(OSError):
        s.run(src)
    assert src.closed and s.closed and c.closed and s.close_reason == "error:OSError"
    with pytest.raises(SessionClosedError):
        s.ingest(obs(1, 50))


def test_raw_dict_and_garbage_are_rejected_not_raised():
    s = session()
    assert s.ingest({"schema": "josvision.obs/1"}).code == "missing_field"
    assert s.ingest(42).code == "bad_type"
    assert s.summary()["admitted"] == 0
