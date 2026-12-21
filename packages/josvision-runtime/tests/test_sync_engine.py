"""RT-04 / RT-05: asociacion estricta imagen-percepcion y motor autonomo."""
import time

import pytest

from josvision_runtime import (
    EngineConfig, FrameIdentity, InferenceOutcome, PoseOutput, RealtimeEngine,
    SimulatedPoseProvider, SyntheticSource,
)
from josvision_runtime.sync import FrameResultAssociator

CLOCK = "mono:test"


def ident(seq, *, gen=1, cam="c1", scope="lab", session="s1", t_origin=None, t_recv=None,
          origin_clock=CLOCK, t_err=1000, fmt="raw_rgb"):
    t_origin = seq * 1000 if t_origin is None else t_origin
    t_recv = seq * 1000 + 100 if t_recv is None else t_recv
    return FrameIdentity(scope=scope, camera_id=cam, session_id=session, generation=gen,
                         seq=seq, t_origin_us=t_origin, origin_clock=origin_clock,
                         t_err_us=t_err, t_recv_us=t_recv, recv_clock=CLOCK,
                         width=64, height=48, fmt=fmt)


def outcome(identity, *, completed_us=None, quality=0.9, status="ok", reason="",
            provider="simulated-pose", is_real=False, t_origin_override=None,
            recv_override=None, origin_clock_override=None, camera_override=None):
    started = (completed_us or identity.t_recv_us + 500) - 300
    completed = completed_us if completed_us is not None else identity.t_recv_us + 500
    pose = PoseOutput(
        joints={} if status == "no_subject" else {
            "nose": {"x": 0.5, "y": 0.2, "visible": True, "q": quality}},
        status=status, reason=reason, quality=0.0 if status == "no_subject" else quality,
        detected=status != "no_subject", provider=provider, is_real=is_real)
    return InferenceOutcome(
        frame_id=identity.frame_id, scope=identity.scope,
        camera_id=camera_override or identity.camera_id, session_id=identity.session_id,
        generation=identity.generation, seq=identity.seq,
        t_origin_us=identity.t_origin_us if t_origin_override is None else t_origin_override,
        origin_clock=identity.origin_clock if origin_clock_override is None else origin_clock_override,
        t_recv_us=identity.t_recv_us if recv_override is None else recv_override,
        recv_clock=CLOCK, pose=pose, inference_started_us=started,
        inference_completed_us=completed, provider_key="sim")


def test_ten_thousand_frames_with_zero_mismatches():
    """T-RT05-01."""
    assoc = FrameResultAssociator(max_age_us=1_000_000, min_quality=0.5)
    for seq in range(1, 10_001):
        fid = ident(seq)
        assoc.expect(fid)
        res = assoc.submit(outcome(fid), now_us=fid.t_recv_us + 500)
        assert res.accepted, (seq, res.reason)
        assert res.perception.frame_id == fid.frame_id
    c = assoc.counters()
    assert c["mismatches"] == 0
    assert c["published"] == 10_000
    assert assoc.pending_count() == 0


def test_out_of_order_results_do_not_regress_state():
    """T-RT05-02: 100, 102, 101, 105, 104, 103."""
    assoc = FrameResultAssociator(max_age_us=10_000_000)
    frames = {s: ident(s) for s in range(100, 106)}
    for f in frames.values():
        assoc.expect(f)
    published = []
    for seq in (100, 102, 101, 105, 104, 103):
        f = frames[seq]
        res = assoc.submit(outcome(f, completed_us=f.t_recv_us + 400), now_us=f.t_recv_us + 400)
        if res.accepted:
            published.append(seq)
            assert assoc.current(("lab", "c1", "s1"), now_us=f.t_recv_us + 400).seq == seq
    assert published == [100, 102, 105]
    assert assoc.counters()["out_of_order"] == 3


def test_missing_result_never_reuses_previous_pose_as_current():
    """T-RT05-03."""
    assoc = FrameResultAssociator(max_age_us=300_000, max_wait_us=50_000)
    f1, f2 = ident(1), ident(2, t_origin=1000, t_recv=1100)
    assoc.expect(f1)
    assert assoc.submit(outcome(f1), now_us=600).accepted
    assoc.expect(f2)
    # el resultado de 2 nunca llega
    assert assoc.expire_missing(200_000) == 1
    assert assoc.counters()["result_missing"] == 1
    cur = assoc.current(("lab", "c1", "s1"), now_us=2_000)
    assert cur.frame_id == f1.frame_id  # no se asocia al fotograma 2
    late = assoc.submit(outcome(f2, completed_us=250_000), now_us=250_000)
    assert not late.accepted and late.reason == "unknown_frame"
    expired = assoc.current(("lab", "c1", "s1"), now_us=400_000)
    assert expired.valid is False and expired.reason == "expired"


def test_delayed_inference_expires_and_is_not_published():
    """T-RT05-04."""
    assoc = FrameResultAssociator(max_age_us=300_000)
    f = ident(1, t_origin=0, t_recv=100)
    assoc.expect(f)
    res = assoc.submit(outcome(f, completed_us=1_000_000), now_us=1_000_000)
    assert not res.accepted and res.reason == "expired"
    assert assoc.current(("lab", "c1", "s1"), now_us=1_000_000).valid is False
    assert assoc.counters()["expired"] == 1


def test_reconnect_sequence_restart_never_mixes_generations():
    """T-RT05-05."""
    assoc = FrameResultAssociator(max_age_us=10_000_000)
    for s in (1, 2, 3):
        f = ident(s, gen=1)
        assoc.expect(f)
        assert assoc.submit(outcome(f), now_us=f.t_recv_us + 300).accepted
    old = ident(4, gen=1)
    assoc.expect(old)  # pendiente de la generacion 1
    new = ident(1, gen=2, t_origin=1_000_000, t_recv=1_000_100)
    assoc.expect(new)
    assert assoc.counters()["abandoned"] == 1
    assert assoc.current(("lab", "c1", "s1"), now_us=1_000_200).reason == "no_result"
    stale = assoc.submit(outcome(old, completed_us=1_000_500), now_us=1_000_500)
    assert not stale.accepted and stale.reason == "stale_generation"
    ok = assoc.submit(outcome(new, completed_us=1_000_600), now_us=1_000_600)
    assert ok.accepted
    cur = assoc.current(("lab", "c1", "s1"), now_us=1_000_700)
    assert cur.generation == 2 and cur.seq == 1 and cur.frame_id == new.frame_id


def test_two_cameras_with_same_sequence_never_cross_associate():
    """T-RT05-06."""
    assoc = FrameResultAssociator(max_age_us=10_000_000)
    a, b = ident(1, cam="c1"), ident(1, cam="c2")
    assoc.expect(a)
    assoc.expect(b)
    wrong = outcome(a, completed_us=1000, camera_override="c2")
    res = assoc.submit(wrong, now_us=1000)
    assert not res.accepted and res.reason == "mismatch"
    assert assoc.counters()["mismatches"] == 1
    assert assoc.current(("lab", "c1", "s1"), now_us=1000).valid is False
    ok_a = assoc.submit(outcome(a, completed_us=1100), now_us=1100)
    ok_b = assoc.submit(outcome(b, completed_us=1200), now_us=1200)
    assert ok_a.accepted and ok_b.accepted
    views = assoc.stats()["current"]
    assert views["lab:c1:s1"]["seq"] == 1 and views["lab:c2:s1"]["seq"] == 1
    assert "lab:c1:s1" in views and "lab:c2:s1" in views


def test_low_quality_recent_result_is_not_valid():
    """T-RT05-09."""
    assoc = FrameResultAssociator(max_age_us=10_000_000, min_quality=0.5)
    f = ident(1)
    assoc.expect(f)
    res = assoc.submit(outcome(f, quality=0.2), now_us=600)
    assert not res.accepted and res.reason == "low_quality"
    assert assoc.current(("lab", "c1", "s1"), now_us=600).valid is False
    f2 = ident(2)
    assoc.expect(f2)
    res2 = assoc.submit(outcome(f2, status="degraded"), now_us=1600)
    assert not res2.accepted and res2.reason == "degraded"


def test_required_capability_missing_rejects_result():
    """T-RT08-08 en la asociacion."""
    assoc = FrameResultAssociator(max_age_us=10_000_000,
                                  required_capabilities=("body.pose2d", "objects"))
    f = ident(1)
    assoc.expect(f)
    res = assoc.submit(outcome(f), now_us=600)
    assert not res.accepted and res.reason == "capability_missing"


def test_association_memory_bounded_when_results_never_arrive():
    """T-RT05-10."""
    assoc = FrameResultAssociator(max_age_us=10_000_000, max_pending=16)
    for s in range(1, 501):
        assoc.expect(ident(s))
    assert assoc.pending_count() <= 16
    assert assoc.counters()["evicted_pending"] >= 480
    assert assoc.counters()["result_missing"] >= 480


# --------------------------------------------------------------------------
# Motor completo
# --------------------------------------------------------------------------

def _wait(pred, timeout=4.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def test_engine_runs_autonomously_without_browser_or_consumers():
    """T-RT04-01 / T-RT04-02."""
    src = SyntheticSource(scope="lab", camera_id="auto", session_id="s1", fps=60, frames=24,
                          width=32, height=24)
    eng = RealtimeEngine(src, SimulatedPoseProvider(),
                         config=EngineConfig(scope="lab", session_id="s1", profile="DIAGNOSTIC"))
    eng.start()
    assert _wait(lambda: eng.status()["processing"]["counters"]["frames_unique"] >= 24, 4.0)
    time.sleep(0.15)
    st = eng.status()
    assert st["processing"]["counters"]["frames_published"] >= 1
    rec = eng.counters.reconcile(selected_pending=st["processing"]["scheduler"]["pending_total"],
                                 inference_inflight=st["processing"]["scheduler"]["inflight_total"])
    assert rec["ok"], rec
    assert st["synchronization"]["current"]["valid"] is True
    assert st["synchronization"]["current"]["pose"]["is_real"] is False
    assert st["processing"]["provider"]["is_real"] is False
    eng.close()


def test_engine_inference_failure_does_not_invent_pose_and_reconciles():
    """T-RT04-07 + T-RT04-11 reconciliacion."""
    src = SyntheticSource(scope="lab", camera_id="fail", session_id="s1", fps=60, frames=20,
                          width=32, height=24)
    prov = SimulatedPoseProvider(fail_every=1, delay_ms=1)
    eng = RealtimeEngine(src, prov,
                         config=EngineConfig(scope="lab", session_id="s1", profile="DIAGNOSTIC"))
    eng.start()
    assert _wait(lambda: src.status()["state"] in ("stopped",), 5.0)
    time.sleep(0.2)
    st = eng.status()
    c = st["processing"]["counters"]
    assert c["frames_inference_failed"] >= 1
    assert c["frames_published"] == 0
    assert st["synchronization"]["current"]["valid"] is False
    assert st["synchronization"]["current"]["pose"] is None
    rec = eng.counters.reconcile(selected_pending=st["processing"]["scheduler"]["pending_total"],
                                 inference_inflight=st["processing"]["scheduler"]["inflight_total"])
    assert rec["ok"], rec
    assert eng.counters.check_failed_sum()
    eng.close()


def test_engine_slow_inference_reports_analyzed_fps_not_video_fps():
    """T-RT05-07: 30 FPS de video con 3 FPS de inferencia no son 30 FPS de percepcion."""
    src = SyntheticSource(scope="lab", camera_id="slow", session_id="s1", fps=30, frames=45,
                          width=32, height=24)
    prov = SimulatedPoseProvider(delay_ms=300)
    eng = RealtimeEngine(src, prov, config=EngineConfig(
        scope="lab", session_id="s1", profile="GENERAL_REALTIME", workers=1))
    eng.start()
    assert _wait(lambda: src.status()["state"] in ("stopped",), 5.0)
    assert _wait(lambda: eng.scheduler.stats()["inference_samples"] >= 3, 3.0)
    st = eng.status()
    achieved = st["processing"]["perception_fps"]
    assert achieved is not None and achieved < 10.0
    assert st["processing"]["input_fps"] is not None and st["processing"]["input_fps"] > 20.0
    assert st["verdict"]["satisfied"] is False
    assert "perception_fps_below_min" in st["verdict"]["reasons"]
    assert "INFERENCE_TOO_SLOW" in st["diagnostics"]["confirmed"]
    eng.close()


def test_engine_reconnect_does_not_mix_generations():
    src = SyntheticSource(scope="lab", camera_id="recon", session_id="s1", fps=60,
                          frames=12, width=32, height=24, fail_after=5)
    src.reconnect_backoff_s = (0.02, 0.02)
    eng = RealtimeEngine(src, SimulatedPoseProvider(),
                         config=EngineConfig(scope="lab", session_id="s1", profile="DIAGNOSTIC"))
    eng.start()
    assert _wait(lambda: src.status()["generation"] >= 2, 4.0)
    assert _wait(lambda: src.status()["state"] == "stopped", 4.0)
    assert _wait(lambda: eng.status()["processing"]["scheduler"]["inflight_total"] == 0
                 and eng.status()["processing"]["scheduler"]["pending_total"] == 0, 3.0)
    time.sleep(0.25)
    st = eng.status()
    assert st["processing"]["counters"]["frames_out_of_order_results"] == 0
    cur = st["synchronization"]["current"]
    assert cur["generation"] == src.status()["generation"]
    assert cur["generation"] >= 2
    eng.close()


def test_engine_stalled_source_is_reported_and_pose_is_not_reused():
    """T-RT10-11 en el motor: congelacion -> percepcion caducada, no esqueleto viejo."""
    src = SyntheticSource(scope="lab", camera_id="stall", session_id="s1", fps=100,
                          frames=100, width=32, height=24, stall_after=3, stall_after_s=0.1)
    eng = RealtimeEngine(src, SimulatedPoseProvider(),
                         config=EngineConfig(scope="lab", session_id="s1",
                                             profile="GENERAL_REALTIME"))
    eng.start()
    assert _wait(lambda: eng.status()["synchronization"]["current"]["valid"] is True, 2.0)
    assert _wait(lambda: eng.status()["synchronization"]["current"]["valid"] is False, 2.0)
    st = eng.status()
    assert st["synchronization"]["current"]["reason"] == "expired"
    assert st["source"]["stalled"] is True
    assert "SOURCE_STALLED" in st["diagnostics"]["confirmed"]
    eng.close()
