"""LAB02.2: reparto con una inferencia por fotograma, colas acotadas y episodios sin pérdida silenciosa."""
from josvision import JOINTS, Observation
from josvision_lab.lab02.distribution import (DROP_OLDEST, NO_SILENT_LOSS, SharedInferenceDistributor)

PERIOD = 100_000


def obs(i):
    joints = {n: {"x": 0.5, "y": 0.2, "visible": True, "q": 0.9} for n in JOINTS}
    return Observation(
        obs_id=f"syn:{i}", seq=i, session_id="lab02", source_id="src", generation=0, track_id="t0",
        kind="body.pose2d", origin="synthetic", nature="observed", t_origin_us=i * PERIOD,
        clock="virtual:main", t_err_us=0, frame="image_norm", frame_size=(640, 480),
        data={"joints": joints}, status="ok", quality=0.9, t_recv_us=i * PERIOD, recv_clock="virtual:main",
    )


def test_one_inference_per_selected_frame_shared_by_all_consumers():
    dist = SharedInferenceDistributor(model="m", config="c", scope="s")
    for n in ("a", "b", "c"):
        dist.add_consumer(n, capacity=10)
    calls = {"n": 0}

    def pose():
        calls["n"] += 1
        return obs(calls["n"] - 1)

    for i in range(10):
        dist.process_frame(source_id="src", generation=0, frame_key=f"f{i}", pose_fn=pose)
    s = dist.summary()
    assert calls["n"] == 10 and s["inferences"] == 10 == s["selected_frames"]
    assert s["inferences_per_selected_frame"] == 1.0
    for n in ("a", "b", "c"):
        assert s["consumers"][n]["offered"] == 10 and s["consumers"][n]["dropped"] == 0
    # mismo fotograma (misma clave): reutiliza resultado, no infiere de nuevo
    dist.process_frame(source_id="src", generation=0, frame_key="f9", pose_fn=pose)
    assert calls["n"] == 10 and dist.summary()["shared_hits"] == 1


def test_slow_consumer_drops_are_counted_and_age_bounded():
    dist = SharedInferenceDistributor()
    dist.add_consumer("slow", capacity=2, policy=DROP_OLDEST)
    for i in range(10):
        dist.process_frame(source_id="src", generation=0, frame_key=f"f{i}", pose_fn=lambda i=i: obs(i))
    c = dist.summary()["consumers"]["slow"]
    assert c["offered"] == 10 and c["dropped"] == 8 and c["pending"] == 2
    mb = dist.mailboxes["slow"]
    assert mb.max_age_us(10 * PERIOD) == 2 * PERIOD
    kept = mb.drain()
    assert [o.obs_id for o in kept] == ["syn:8", "syn:9"]      # se conserva lo más reciente


def test_episodes_never_dropped_silently():
    dist = SharedInferenceDistributor()
    dist.add_consumer("slow", capacity=2)
    for i in range(5):
        dist.process_frame(source_id="src", generation=0, frame_key=f"f{i}",
                           pose_fn=lambda i=i: obs(i), event=f"ep{i}")
    c = dist.summary()["consumers"]["slow"]
    assert c["episodes_offered"] == 5
    assert c["episodes_rejected"] == 3          # rechazo EXPLÍCITO y contado
    delivered = dist.mailboxes["slow"].drain_episodes()
    assert delivered == ["ep0", "ep1"]
    assert dist.summary()["consumers"]["slow"]["episodes_delivered"] == 2


def test_source_restart_new_generation_does_not_reuse_cache_or_reset_counters():
    dist = SharedInferenceDistributor()
    dist.add_consumer("c", capacity=4)
    calls = {"n": 0}

    def pose():
        calls["n"] += 1
        return obs(calls["n"] - 1)

    dist.process_frame(source_id="src", generation=0, frame_key="f0", pose_fn=pose)
    dist.process_frame(source_id="src", generation=1, frame_key="f0", pose_fn=pose)
    s = dist.summary()
    assert calls["n"] == 2 and s["inferences"] == 2 and s["shared_hits"] == 0
    assert s["generations_seen"] == [0, 1]


def test_consumer_disconnect_and_reconnect():
    dist = SharedInferenceDistributor()
    dist.add_consumer("c", capacity=2)
    dist.disconnect("c")
    for i in range(3):
        dist.process_frame(source_id="src", generation=0, frame_key=f"f{i}", pose_fn=lambda i=i: obs(i))
    c = dist.summary()["consumers"]["c"]
    assert c["connected"] is False and c["dropped"] == 3 and c["pending"] == 0
    dist.reconnect("c")
    dist.process_frame(source_id="src", generation=0, frame_key="f3", pose_fn=lambda: obs(3))
    c = dist.summary()["consumers"]["c"]
    assert c["connected"] is True and c["reconnects"] == 1 and c["pending"] == 1
    assert c["offered"] == 4 and c["dropped"] == 3


def test_two_isolated_installations_do_not_share_results():
    a = SharedInferenceDistributor(model="m", config="c", scope="s")
    b = SharedInferenceDistributor(model="m", config="c", scope="s")
    a.add_consumer("x", capacity=2)
    b.add_consumer("y", capacity=2)
    calls = {"n": 0}

    def pose():
        calls["n"] += 1
        return obs(calls["n"] - 1)

    a.process_frame(source_id="src", generation=0, frame_key="f0", pose_fn=pose)
    b.process_frame(source_id="src", generation=0, frame_key="f0", pose_fn=pose)
    assert calls["n"] == 2
    assert a.summary()["shared_hits"] == 0 and b.summary()["shared_hits"] == 0


def test_no_silent_loss_state_policy_rejects_explicitly():
    dist = SharedInferenceDistributor()
    dist.add_consumer("c", capacity=1, policy=NO_SILENT_LOSS)
    for i in range(3):
        dist.process_frame(source_id="src", generation=0, frame_key=f"f{i}", pose_fn=lambda i=i: obs(i))
    c = dist.summary()["consumers"]["c"]
    assert c["pending"] == 1 and c["overflow_rejected"] == 2 and c["dropped"] == 0
