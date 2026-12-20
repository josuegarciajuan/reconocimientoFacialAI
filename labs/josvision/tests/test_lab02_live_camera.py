"""LAB02.1: entrada en directo con reloj virtual, doble de cámara, congelación y reconexión."""
import pytest

from josvision import JOINTS, Joint, Observation, Session, SessionConfig, Tick, VirtualClock
from josvision_lab.lab02.live_camera import (CLOCK_DOMAIN_LIVE, CameraEvent, LatestFrameCapture,
                                             LiveCameraSource, ScriptedCamera, estimate_capture_delay)
from josvision_lab.providers.pose_onnx import PoseEstimate, ProviderForbiddenError

PERIOD = 33_333


class DummyPose:
    def __init__(self, status="ok"):
        self.calls = 0
        self.status = status

    def __call__(self, payload, size):
        self.calls += 1
        joints = {}
        if self.status != "no_subject":
            for i, name in enumerate(JOINTS):
                joints[name] = Joint(0.2 + (i % 5) * 0.1, 0.1 + (i // 5) * 0.1, True, 0.9)
        st = "no_subject" if self.status == "no_subject" else self.status
        return PoseEstimate(joints, 0.9, st, "" if st == "ok" else st, calls=self.calls)


def _frames(n, t0=1_000_000, conn_at=None, dup_at=()):
    evs = []
    for i in range(n):
        payload = b"frame-%d" % (i - 1 if i in dup_at else i)
        conn = 0 if (conn_at is None or i < conn_at) else 1
        evs.append(CameraEvent(t0 + i * PERIOD, payload, (1280, 720), conn))
    return evs


def test_live_observation_contract_and_times():
    pose = DummyPose()
    src = LiveCameraSource(ScriptedCamera(_frames(3)), pose, delay_us=50_000, delay_err_us=2_000)
    obs = [o for o in src if isinstance(o, Observation)]
    assert len(obs) == 3
    for i, o in enumerate(obs):
        assert Observation.from_dict(o.to_dict()).obs_id == o.obs_id   # contrato válido
        assert o.origin == "live" and o.nature == "observed"
        assert o.clock == CLOCK_DOMAIN_LIVE and o.recv_clock == CLOCK_DOMAIN_LIVE
        assert o.t_recv_us == 1_000_000 + i * PERIOD
        assert o.t_origin_us == o.t_recv_us - 50_000
        assert o.t_err_us == 2_000
        assert o.status == "ok"
        assert o.provenance["frozen"] is False
    assert pose.calls == 3 == src.inference_calls


def test_frozen_frame_by_hash_emits_degraded_without_new_inference():
    pose = DummyPose()
    src = LiveCameraSource(ScriptedCamera(_frames(4, dup_at=(2,))), pose)
    obs = [o for o in src if isinstance(o, Observation)]
    assert len(obs) == 4
    assert pose.calls == 3 and src.inference_calls == 3
    assert src.frozen_frames == 1
    frozen = obs[2]
    assert frozen.status == "degraded"
    assert frozen.provenance["frozen"] is True
    assert frozen.provenance["scene_reason"] == "frozen_frame"
    assert frozen.data["joints"] == obs[1].data["joints"]


def test_reconnection_starts_new_generation_and_seq():
    pose = DummyPose()
    src = LiveCameraSource(ScriptedCamera(_frames(5, conn_at=3)), pose)
    obs = [o for o in src if isinstance(o, Observation)]
    assert [o.generation for o in obs] == [0, 0, 0, 1, 1]
    assert [o.seq for o in obs] == [0, 1, 2, 0, 1]
    assert src.reconnections == 1
    assert len({o.obs_id for o in obs}) == 5


def test_silent_camera_emits_tick_and_session_expires():
    evs = _frames(2) + [CameraEvent(1_000_000 + 2 * PERIOD + 500_000, None)]
    src = LiveCameraSource(ScriptedCamera(evs), DummyPose(), delay_us=10_000, delay_err_us=1_000)
    cfg = SessionConfig(session_id="lab02", profile="lab.minimal", capabilities=("observations",),
                        ttl_us=300_000)
    session = Session(cfg, VirtualClock(CLOCK_DOMAIN_LIVE))
    summary = session.run(src)
    assert src.silent_ticks == 1
    assert summary["admitted"] == 2 and summary["ticks"] == 1
    assert summary["degradations"] >= 1
    st = session.state("live-cam-0")
    assert st.validity == "expired"


def test_latest_frame_capture_replaces_old_and_counts_drops():
    cap = LatestFrameCapture(lambda: None)
    for i in range(5):
        cap.push(CameraEvent(1_000_000 + i * PERIOD, b"f%d" % i, (640, 480), 0))
    c = cap.counters()
    assert c["frames_read"] == 5 and c["frames_dropped"] == 4
    last = cap.take()
    assert last.payload == b"f4"
    assert cap.take() is None
    cap.start()
    cap.stop()


def test_estimate_capture_delay_with_30_flashes():
    jitter = [0, 500, -500, 1000, -1000, 1500, -1500, 250, -250, 750, -750, 0, 800, -800, 1200, -1200,
              300, -300, 900, -900, 100, -100, 600, -600, 1400, -1400, 400, -400, 1100, -1100]
    pairs = [(1_000_000 + i * 100_000, 1_000_000 + i * 100_000 + 42_000 + j) for i, j in enumerate(jitter)]
    d = estimate_capture_delay(pairs)
    assert d["n"] == 30
    assert d["median_us"] == 42_000
    assert d["p95_us"] >= 42_000
    assert d["sigma_us"] > 0


def test_provider_forbidden_env_blocks_live_source(monkeypatch):
    monkeypatch.setenv("JOSVISION_FORBID_PROVIDER", "1")
    with pytest.raises(ProviderForbiddenError):
        LiveCameraSource(ScriptedCamera([]), DummyPose())
