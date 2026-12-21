"""RT-04 / RT-07: planificador multicamara, deduplicacion, equidad y saturacion."""
import threading
import time

import pytest

from josvision_runtime.inference import PoseOutput, ProviderError, SimulatedPoseProvider
from josvision_runtime.profiles import get_profile
from josvision_runtime.scheduler import PerceptionScheduler
from josvision_runtime.sources import LocalClock
from josvision_runtime.timing import FrameIdentity


class FailProvider:
    def __init__(self):
        self.calls = 0

    def info(self):
        return SimulatedPoseProvider().info()

    def warmup(self):
        return {}

    def infer(self, payload, width, height, fmt):
        self.calls += 1
        raise ProviderError("fallo inyectado")

    def close(self):
        return None


def frame(seq, cam="c1", scope="lab", clock=None, session="s1", gen=1):
    clock = clock or LocalClock()
    now = clock.now_us()
    return FrameIdentity(scope=scope, camera_id=cam, session_id=session, generation=gen,
                         seq=seq, t_origin_us=now, origin_clock=clock.domain, t_err_us=1000,
                         t_recv_us=now, recv_clock=clock.domain, width=32, height=24,
                         fmt="raw_rgb")


def wait(pred, timeout=3.0, step=0.01):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def test_dedup_one_inference_per_frame_for_compatible_consumers():
    """T-RT04-09 / T-RT07-09."""
    clock = LocalClock()
    prov = SimulatedPoseProvider()
    results = []
    sched = PerceptionScheduler({"sim": prov}, clock=clock, on_result=results.append)
    sched.register_camera("lab", "c1", "s1", provider_key="sim", profile=get_profile("DIAGNOSTIC"))
    sched.start()
    try:
        f = frame(1, clock=clock)
        assert sched.submit(f, b"x" * 10, "raw_rgb", 32, 24) == "queued"
        assert sched.submit(f, b"x" * 10, "raw_rgb", 32, 24) == "dedup"
        assert wait(lambda: len(results) == 1)
        assert len(results) == 1
        assert sched.stats()["cameras"]["lab:c1:s1"]["dedup"] == 1
    finally:
        sched.stop()


def test_bounded_queue_replaces_pending_frame_instead_of_growing():
    clock = LocalClock()
    prov = SimulatedPoseProvider()
    sched = PerceptionScheduler({"sim": prov}, clock=clock)
    sched.register_camera("lab", "c1", "s1", provider_key="sim", profile=get_profile("DIAGNOSTIC"))
    statuses = []
    for s in range(1, 21):
        statuses.append(sched.submit(frame(s, clock=clock), b"x", "raw_rgb", 32, 24))
    stats = sched.stats()
    assert stats["pending_total"] <= 1
    assert statuses.count("queued_replaced") == 19
    cam = stats["cameras"]["lab:c1:s1"]
    assert cam["replaced_older"] == 19
    assert cam["queued"] == 20  # nunca crece la cola: solo el ultimo pendiente


def test_fairness_cameras_at_5_25_and_60_fps():
    """T-RT07-06: una camara rapida no monopoliza a las lentas."""
    clock = LocalClock()
    prov = SimulatedPoseProvider(delay_ms=4)
    sched = PerceptionScheduler({"sim": prov}, clock=clock, workers=2)
    policies = {}
    for cam, profile_id in (("slow", "DIAGNOSTIC"), ("mid", "PERSON_TRACKING"), ("fast", "FAST_GESTURES")):
        p = get_profile(profile_id)
        sched.register_camera("lab", cam, "s1", provider_key="sim", profile=p)
        policies[cam] = p
    sched.start()

    def feeder(cam, fps, seconds=0.6):
        interval = 1.0 / fps
        end = time.time() + seconds
        seq = 0
        while time.time() < end:
            seq += 1
            sched.submit(frame(seq, cam=cam, clock=clock), b"x" * 64, "raw_rgb", 32, 24)
            time.sleep(interval)

    threads = [
        threading.Thread(target=feeder, args=("slow", 5)),
        threading.Thread(target=feeder, args=("mid", 25)),
        threading.Thread(target=feeder, args=("fast", 60)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    time.sleep(0.25)
    stats = sched.stats()["cameras"]
    sched.stop()
    slow = stats["lab:slow:s1"]
    mid = stats["lab:mid:s1"]
    fast = stats["lab:fast:s1"]
    assert slow["completed"] >= 1 and slow["achieved_fps"] is not None
    assert 1.0 <= slow["achieved_fps"] <= 8.0
    assert mid["completed"] >= 2 and fast["completed"] > mid["completed"]
    assert fast["achieved_fps"] <= 65.0


def test_saturation_declared_and_recovery_without_backlog():
    """T-RT07-10 / T-RT07-11."""
    clock = LocalClock()
    prov = SimulatedPoseProvider(delay_ms=80)
    results = []
    sched = PerceptionScheduler({"sim": prov}, clock=clock, workers=1,
                                on_result=results.append)
    for cam in ("a", "b", "c"):
        sched.register_camera("lab", cam, "s1", provider_key="sim",
                              profile=get_profile("FAST_GESTURES"))
    sched.start()
    for s in range(1, 31):
        for cam in ("a", "b", "c"):
            sched.submit(frame(s, cam=cam, clock=clock), b"x" * 16, "raw_rgb", 32, 24)
        time.sleep(0.002)
    time.sleep(0.5)  # deja que venzan los plazos del trabajo pendiente
    stats = sched.stats()
    assert stats["saturation"] is True
    assert stats["pending_total"] <= 3
    completed_at_load = stats["cameras"]["lab:a:s1"]["completed"] + \
        stats["cameras"]["lab:b:s1"]["completed"] + stats["cameras"]["lab:c:s1"]["completed"]
    assert wait(lambda: sched.stats()["pending_total"] == 0, 2.0)
    time.sleep(0.3)
    after = sched.stats()
    completed_after = after["cameras"]["lab:a:s1"]["completed"] + \
        after["cameras"]["lab:b:s1"]["completed"] + after["cameras"]["lab:c:s1"]["completed"]
    sched.stop()
    # tras retirar la carga no se procesa trabajo historico acumulado
    assert completed_after - completed_at_load <= 3
    assert len(results) == completed_after


def test_failing_camera_does_not_stop_others():
    """T-RT07-07 / T-RT07-08."""
    clock = LocalClock()
    good, bad = SimulatedPoseProvider(delay_ms=1), FailProvider()
    results, errors = [], []
    sched = PerceptionScheduler({"good": good, "bad": bad}, clock=clock,
                                on_result=results.append,
                                on_error=lambda ident, code: errors.append((ident.camera_id, code)))
    sched.register_camera("lab", "ok", "s1", provider_key="good", profile=get_profile("DIAGNOSTIC"))
    sched.register_camera("lab", "ko", "s1", provider_key="bad", profile=get_profile("DIAGNOSTIC"))
    sched.start()
    for s in range(1, 6):
        sched.submit(frame(s, cam="ko", clock=clock), b"x", "raw_rgb", 32, 24)
        sched.submit(frame(s, cam="ok", clock=clock), b"x", "raw_rgb", 32, 24)
        time.sleep(0.06)
    assert wait(lambda: len(errors) >= 1 and len(results) >= 2)
    stats = sched.stats()["cameras"]
    sched.stop()
    assert stats["lab:ko:s1"]["failed"] >= 1
    assert stats["lab:ok:s1"]["completed"] >= 2


def test_incompatible_providers_do_not_mix_results():
    """T-RT04-10."""
    clock = LocalClock()
    a = SimulatedPoseProvider(quality=0.9)
    b = SimulatedPoseProvider(quality=0.2)
    res = []
    sched = PerceptionScheduler({"pa": a, "pb": b}, clock=clock, on_result=res.append)
    sched.register_camera("lab", "cam_a", "s1", provider_key="pa", profile=get_profile("DIAGNOSTIC"))
    sched.register_camera("lab", "cam_b", "s1", provider_key="pb", profile=get_profile("DIAGNOSTIC"))
    sched.start()
    sched.submit(frame(1, cam="cam_a", clock=clock), b"x", "raw_rgb", 32, 24)
    sched.submit(frame(1, cam="cam_b", clock=clock), b"x", "raw_rgb", 32, 24)
    assert wait(lambda: len(res) == 2)
    sched.stop()
    by_cam = {r.camera_id: r for r in res}
    assert by_cam["cam_a"].provider_key == "pa"
    assert by_cam["cam_b"].provider_key == "pb"
    assert by_cam["cam_a"].pose.quality != by_cam["cam_b"].pose.quality


def test_unregistered_camera_and_unknown_provider_are_explicit():
    clock = LocalClock()
    sched = PerceptionScheduler({"sim": SimulatedPoseProvider()}, clock=clock)
    status = sched.submit(frame(1, cam="ghost", clock=clock), b"x", "raw_rgb", 32, 24)
    assert status == "not_registered"
    with pytest.raises(ProviderError):
        sched.register_camera("lab", "c1", "s1", provider_key="nope",
                              profile=get_profile("DIAGNOSTIC"))
