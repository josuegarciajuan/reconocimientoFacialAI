"""Adaptador vídeo->Observation: every_n, PTS/FPS con t_err, huecos, revisión y contador."""
import pytest

from josvision import Observation, RunReader, RunWriter
from josvision_lab.providers.pose_onnx import PoseProvider, PoseEstimate
from josvision_lab.providers.video_pose import ListDecoder, VideoPoseSource, review_draw_plan
from josvision import Joint, JOINTS

SRC = (640, 480)


class DummyProvider:
    """Proveedor mínimo para probar el adaptador de vídeo (sin ONNX)."""
    PROVIDER_NAME = "dummy"
    input_size = (192, 256)
    channel_order = "rgb"

    def __init__(self, status="ok"):
        self.calls = 0
        self.status = status

    def infer(self, frame):
        self.calls += 1
        joints = {}
        for i, name in enumerate(JOINTS):
            if self.status == "no_subject":
                continue
            x = 0.2 + (i % 5) * 0.1
            y = 0.1 + (i // 5) * 0.1
            joints[name] = Joint(round(x, 6), round(y, 6), True, 0.9)
        if self.status == "no_subject":
            return PoseEstimate({}, 0.0, "no_subject", "no_subject", calls=self.calls)
        if self.status == "degraded":
            return PoseEstimate(joints, 0.3, "degraded", "low_quality", calls=self.calls)
        return PoseEstimate(joints, 0.9, "ok", "", calls=self.calls)


def _obs_for(obs):
    # Valida contra el contrato del núcleo usando Observation.from_dict(obs.to_dict())
    return Observation.from_dict(obs.to_dict())


def test_every_n_selects_frames_and_exactly_one_inference_each():
    prov = DummyProvider()
    dec = ListDecoder(frames=[object()] * 10, size=SRC, fps=30.0, pts_us=None)
    src = VideoPoseSource("x.mp4", prov, every_n=3, decoder=dec, take_name="A")
    obs = list(src)
    assert len(obs) == 4                       # índices 0,3,6,9
    assert prov.calls == 4 == src.inference_calls == src.selected_frames
    for o in obs:
        _obs_for(o)
        assert o.origin == "recorded" and o.nature == "observed"
        assert o.kind == "body.pose2d" and o.frame == "image_norm"
        assert o.frame_size == SRC
        assert o.clock == "pts:A"
        assert o.t_err_us >= 1                 # FPS: >= 1 periodo
    assert src.gaps == []
    # fallback índice/FPS: 30 fps => periodo ~33333 us
    assert obs[1].t_origin_us == round(3 * 1_000_000 / 30.0)
    assert obs[1].t_err_us >= 33_333


def test_pts_gives_t_origin_and_declared_error():
    prov = DummyProvider()
    pts = [1_000_000, 1_033_333, 1_066_666, 1_100_000]
    dec = ListDecoder(frames=[object()] * 4, size=SRC, fps=30.0, pts_us=pts)
    src = VideoPoseSource("x.mp4", prov, every_n=1, decoder=dec, take_name="A", t_err_pts_us=1000)
    obs = list(src)
    assert [o.t_origin_us for o in obs] == pts
    assert all(o.t_err_us == 1000 for o in obs)
    assert all(o.provenance["time_basis"] == "pts" for o in obs)
    assert src.info()["pts_mode"] == "pts"


def test_unreadable_frame_declares_gap_without_inference():
    prov = DummyProvider()
    frames = [object(), None, object(), object()]
    dec = ListDecoder(frames=frames, size=SRC, fps=10.0, pts_us=None)
    src = VideoPoseSource("x.mp4", prov, every_n=1, decoder=dec, take_name="A")
    obs = list(src)
    assert len(obs) == 3 and prov.calls == 3
    assert src.gaps == [{"seq": 1, "frame_index": 1, "t_us": 100_000, "reason": "unreadable_frame"}]
    assert [o.seq for o in obs] == [0, 2, 3]   # el hueco queda visible en seq


def test_no_subject_and_degraded_are_respected():
    for st in ("no_subject", "degraded"):
        prov = DummyProvider(status=st)
        dec = ListDecoder(frames=[object()], size=SRC, fps=25.0)
        src = VideoPoseSource("x.mp4", prov, decoder=dec, take_name="A")
        o = list(src)[0]
        _obs_for(o)
        assert o.status == st
        if st == "no_subject":
            assert o.data["joints"] == {} and o.quality is None


def test_review_draw_plan_marks_skeleton_unreliable_and_time():
    joints = {name: Joint(0.5, 0.5, True, 0.9) for name in JOINTS}
    joints["left_wrist"] = Joint(None, None, False, 0.0)
    joints["right_wrist"] = Joint(0.6, 0.5, True, 0.2)   # visible pero no fiable
    plan = review_draw_plan(joints, 1_234_000, min_q=0.5)
    assert len(plan["skeleton_segments"]) > 0
    assert plan["time_label_us"] == 1_234_000
    assert "left_wrist" in plan["unreliable_points"]
    assert "right_wrist" in plan["unreliable_points"]
    assert "nose" not in plan["unreliable_points"]


def test_observation_is_serializable_by_store(tmp_path):
    prov = DummyProvider()
    dec = ListDecoder(frames=[object(), object()], size=SRC, fps=30.0)
    src = VideoPoseSource("x.mp4", prov, decoder=dec, take_name="A")
    w = RunWriter(str(tmp_path), "r1", {"mode": "normal", "session_id": "s", "config": {},
                                        "source": src.info(), "clock": src.clock})
    for o in src:
        w.write_sample(o)
    w.finalize("complete", "end_of_stream", {}, 0)
    got = list(RunReader(str(tmp_path / "r1")).iter_samples())
    assert len(got) == 2 and got[0].origin == "recorded"


def test_forbidden_env_blocks_video_source(monkeypatch):
    from josvision_lab.providers.pose_onnx import ProviderForbiddenError
    monkeypatch.setenv("JOSVISION_FORBID_PROVIDER", "1")
    with pytest.raises(ProviderForbiddenError):
        VideoPoseSource("x.mp4", DummyProvider(), decoder=ListDecoder([object()], size=SRC))
