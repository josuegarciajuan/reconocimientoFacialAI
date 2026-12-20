import pytest
from josvision import ArmConfig, Observation, Session, SessionConfig, VirtualClock, summarize_gestures

CLK = "virtual:main"


def frame(seq, t_ms, *, ly=0.7, ry=0.7, scale=0.30, cx=0.5, sy=0.4, rx=None, lshoulder=True, rwrist=True):
    h = scale / 2
    j = {"right_shoulder": {"x": cx - h, "y": sy, "visible": True, "q": 0.9},
         "right_wrist": {"x": rx if rx is not None else cx - h, "y": ry, "visible": rwrist, "q": 0.9} if rwrist
         else {"x": None, "y": None, "visible": False, "q": 0.0},
         "left_wrist": {"x": cx + h, "y": ly, "visible": True, "q": 0.9}}
    j["left_shoulder"] = ({"x": cx + h, "y": sy, "visible": True, "q": 0.9} if lshoulder
                          else {"x": None, "y": None, "visible": False, "q": 0.0})
    return Observation(obs_id=f"a{seq}", seq=seq, session_id="s", source_id="cam", generation=0, track_id="t",
                       kind="body.pose2d", origin="synthetic", nature="observed", t_origin_us=int(t_ms * 1000),
                       clock=CLK, t_err_us=0, frame="image_norm", frame_size=(1000, 1000), data={"joints": j},
                       t_recv_us=int(t_ms * 1000), recv_clock=CLK)


def run(frames, caps=("observations", "arm.metrics", "arm.episodes"), cfg=None):
    s = Session(SessionConfig(session_id="s", profile="lab.arms", capabilities=caps, arm=cfg or ArmConfig()), VirtualClock(CLK))
    out = []
    from josvision import Consumer
    class C(Consumer):
        name = "c"; needs = ("observations", "arm.metrics")
        def on_sample(self, o, ctx): out.append((o, ctx.arm))
    s.add_consumer(C())
    for f in frames:
        s.ingest(f)
    return s, out


def series(fn, t_end=3000, step=50):
    return [fn(i, i * step) for i in range(t_end // step + 1)]


def test_still_hand_up_is_raised_and_still_independent_flags():
    fr = series(lambda i, t: frame(i, t, ry=0.2))
    s, out = run(fr)
    m = out[-1][1]
    assert m.right.cls == "raised" and m.motion_rel_s == pytest.approx(0.0)
    assert m.right.phase == "raised" and m.right.wrist_speed_rel_s == pytest.approx(0.0)


def test_moving_below_shoulder_is_not_raised():
    fr = series(lambda i, t: frame(i, t, ry=0.62 + (0.1 if i % 2 else 0.0)))
    s, out = run(fr)
    assert s.summary()["events_emitted"] == 0
    assert all(m.right.cls != "raised" for _, m in out)
    assert out[-1][1].motion_rel_s > 0.5            # hay movimiento y no hay elevación


def test_scale_invariance_same_events_at_two_scales_and_positions():
    def evs(scale, cx, sy, up, rest):
        fr = series(lambda i, t: frame(i, t, scale=scale, cx=cx, sy=sy, ry=up if 500 <= t < 2000 else rest), 4000)
        s, _ = run(fr)
        return s
    a = evs(0.30, 0.5, 0.40, 0.20, 0.70)
    b = evs(0.12, 0.3, 0.55, 0.40, 0.75)
    assert a.summary()["events_emitted"] == b.summary()["events_emitted"] == 2


def test_missing_shoulder_degrades_scale_but_wrist_still_usable_by_others():
    fr = series(lambda i, t: frame(i, t, ry=0.2, lshoulder=False))
    s, out = run(fr)
    o, m = out[-1]
    assert m.scale is None and m.scale_reason == "shoulder_missing" and m.motion_rel_s is None
    assert o.joints()["right_wrist"].visible and o.joints()["right_wrist"].y == 0.2   # la observación sigue siendo válida
    assert s.state("cam").validity == "valid"
    assert s.summary()["events_emitted"] == 0                                           # sin escala no se infieren episodios


def test_short_gap_inside_gesture_is_tolerated_long_gap_interrupts():
    ok = series(lambda i, t: frame(i, t, ry=0.2), 2000)
    ok = [f for f in ok if not (800 <= f.t_origin_us / 1000 < 900)]          # hueco de 150 ms < max_gap
    s, _ = run(ok); s.close(); evs = [e.phase for e in _events(s)]
    assert "closed" in evs and _events(s)[-1].closure_reason == "stream_end"
    bad = [f for f in series(lambda i, t: frame(i, t, ry=0.2), 2000) if not (800 <= f.t_origin_us / 1000 < 1200)]
    s2, _ = run(bad); s2.close()
    e = _events(s2)
    assert any(x.closure_reason == "signal_lost" and not x.end_observed and x.end_us is None for x in e)


def _events(s):
    return s.recent_events()
