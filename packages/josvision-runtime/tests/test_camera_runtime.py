"""CameraRuntime compartido: clave generica, deduplicacion y recolecta."""
import time

from josvision_runtime import (
    CameraRuntime, CameraRuntimePool, SimulatedPoseProvider, SyntheticSource, get_profile,
)
from josvision_runtime.camera_runtime import canonical_provider_name, make_runtime_key


def _runtime(key, session_id="rts-a", consumers_ttl_s=10.0, startup_ttl_s=20.0):
    src = SyntheticSource(scope="lab", camera_id="c1", session_id=session_id, fps=30,
                          frames=1000, width=32, height=24)
    prov = SimulatedPoseProvider()
    prof = get_profile("DIAGNOSTIC")
    return CameraRuntime.create(
        key=key, scope="lab", instance="ojos", camera_id="c1", camera={"id": "c1"},
        source_kind="synthetic", source_real=False, source=src, provider=prov,
        clock=src.clock, profile=prof, provider_info=prov.info().as_dict(),
        revision="rev", session_id=session_id,
        consumers_ttl_s=consumers_ttl_s, startup_ttl_s=startup_ttl_s)


def test_runtime_key_is_generic_and_provider_canonical():
    assert canonical_provider_name("auto") == "mediapipe-pose-server"
    assert canonical_provider_name("real") == "mediapipe-pose-server"
    assert canonical_provider_name("mediapipe") == "mediapipe-pose-server"
    assert canonical_provider_name("simulated") == "simulated-pose"
    assert canonical_provider_name("simulated-pose") == "simulated-pose"
    assert canonical_provider_name("rtmpose") == "rtmpose-onnx"
    k1 = make_runtime_key(scope="ojos", instance="ojos", camera_id="1",
                          source_kind="mjpeg_http", provider="mediapipe-pose-server",
                          profile="GENERAL_REALTIME")
    k2 = make_runtime_key(scope="ojos", instance="ojos", camera_id="1",
                          source_kind="mjpeg_http", provider="mediapipe-pose-server",
                          profile="GENERAL_REALTIME")
    assert k1 == k2 and len(k1) == 6
    # El modelo concreto de camara no entra en la clave.
    assert "cam-portatil" not in repr(k1)


def test_pool_returns_same_runtime_for_same_key():
    key = make_runtime_key(scope="ojos", instance="ojos", camera_id="1",
                           source_kind="synthetic", provider="simulated-pose",
                           profile="DIAGNOSTIC")
    pool = CameraRuntimePool()
    rt = pool.register(_runtime(key))
    try:
        assert pool.get_by_key(key) is rt
        assert pool.get("rts-a") is rt
        other_key = make_runtime_key(scope="ojos", instance="ojos", camera_id="1",
                                     source_kind="synthetic", provider="simulated-pose",
                                     profile="GENERAL_REALTIME")
        assert pool.get_by_key(other_key) is None
        pool.remove("rts-a")
        assert pool.get_by_key(key) is None
    finally:
        rt.close()
        pool.stop()


def test_idle_reaping_respects_subscribers_and_startup():
    key = ("lab", "ojos", "c1", "synthetic", "simulated-pose", "DIAGNOSTIC")
    rt = _runtime(key, consumers_ttl_s=10.0, startup_ttl_s=20.0)
    try:
        t0 = rt.started_at_s
        # nunca conecto consumidor: no se recolecta antes del arranque
        assert rt.should_reap(t0 + 5.0) is False
        assert rt.should_reap(t0 + 21.0) is True
        # con consumidor conectado no se recolecta
        rt.update_subscribers(1, t0 + 1.0)
        assert rt.should_reap(t0 + 5.0) is False
        # al dejar de observarlo, se recolecta tras consumers_ttl_s
        rt.update_subscribers(1, t0 + 100.0)
        assert rt.should_reap(t0 + 105.0) is False
        assert rt.should_reap(t0 + 111.0) is True
    finally:
        rt.close()


def test_pool_sweep_reaps_only_empty_channels():
    class FakeTransport:
        def __init__(self):
            self.subs = {"ch-active": [object()], "ch-empty": []}

        def channel_stats(self, channel):
            return {"channel": channel, "subscribers": list(self.subs.get(channel, []))}

    key_active = ("lab", "ojos", "a", "synthetic", "simulated-pose", "DIAGNOSTIC")
    key_empty = ("lab", "ojos", "b", "synthetic", "simulated-pose", "DIAGNOSTIC")
    rt_active = _runtime(key_active, "rts-a", consumers_ttl_s=1.0, startup_ttl_s=None)
    rt_empty = _runtime(key_empty, "rts-b", consumers_ttl_s=1.0, startup_ttl_s=None)
    for rt, ch in ((rt_active, "ch-active"), (rt_empty, "ch-empty")):
        rt.channel = ch
        # ambos tuvieron un consumidor que luego desaparecio
        rt.update_subscribers(1, time.time() - 10.0)
    transport = FakeTransport()
    reaped = []
    pool = CameraRuntimePool(transport_getter=lambda: transport,
                             consumers_ttl_s=1.0, startup_ttl_s=None,
                             on_reap=lambda rt: reaped.append(rt.session_id))
    pool.register(rt_active)
    pool.register(rt_empty)
    try:
        out = pool.sweep(now_s=time.time())
        assert rt_active.session_id not in reaped
        assert reaped == [rt_empty.session_id] and len(out) == 1
    finally:
        rt_active.close()
        pool.stop()
