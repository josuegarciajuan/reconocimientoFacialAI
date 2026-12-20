import json
import pytest
from josvision import ContractError, Observation, UnsupportedVersion
from josvision.jsonio import dumps, loads


def pose(**over):
    joints = {
        "left_shoulder": {"x": 0.65, "y": 0.4, "visible": True, "q": 0.9},
        "right_shoulder": {"x": 0.35, "y": 0.4, "visible": True, "q": 0.9},
        "right_wrist": {"x": None, "y": None, "visible": False, "q": 0.0},
    }
    d = dict(obs_id="o1", seq=0, session_id="s", source_id="cam", generation=0, track_id="t0",
             kind="body.pose2d", origin="synthetic", nature="observed", t_origin_us=1000, clock="virtual:main",
             t_err_us=0, frame="image_norm", frame_size=(1280, 720), data={"joints": joints},
             t_recv_us=1500, recv_clock="virtual:main", provenance={"provider": "x"})
    d.update(over)
    return Observation(**d)


def distance():
    return Observation(obs_id="d1", seq=0, session_id="s", source_id="range0", generation=0, track_id=None,
                       kind="scalar.distance", origin="live", nature="observed", t_origin_us=5, clock="mono:a",
                       t_err_us=100, frame="sensor:range0", data={"value": 1.25}, unit="m", quality=0.8)


def test_roundtrip_dict_and_json_identity():
    for o in (pose(), distance()):
        again = Observation.from_dict(loads(dumps(o.to_dict())))
        assert again == o
        assert dumps(again.to_dict()) == dumps(o.to_dict())


def test_hidden_point_stays_unknown_not_zero():
    o = Observation.from_dict(loads(dumps(pose().to_dict())))
    j = o.joints()["right_wrist"]
    assert j.x is None and j.y is None and j.visible is False


def test_generic_sample_needs_no_joints_and_keeps_unit():
    o = distance()
    assert o.joints() == {} and o.unit == "m" and o.data["value"] == 1.25


def test_observation_is_immutable():
    o = pose()
    with pytest.raises(TypeError):
        o.data["joints"]["left_shoulder"]["x"] = 0.0
    with pytest.raises(Exception):
        o.seq = 3


def test_aspect_uses_frame_size():
    assert pose().aspect == pytest.approx(1280 / 720)


@pytest.mark.parametrize("mutate,code", [
    (lambda d: d.pop("obs_id"), "missing_field"),
    (lambda d: d.update(seq=True), "bad_type"),
    (lambda d: d.update(t_origin_us=-1), "impossible_time"),
    (lambda d: d.update(origin="imaginary"), "bad_enum"),
    (lambda d: d["data"]["joints"]["left_shoulder"].update(x=1.5), "coordinate_out_of_range"),
    (lambda d: d["data"]["joints"]["left_shoulder"].update(x=float("nan")), "non_finite_number"),
    (lambda d: d["data"]["joints"]["left_shoulder"].update(q=1.2), "bad_quality"),
    (lambda d: d["data"]["joints"]["left_shoulder"].update(x=None), "missing_field"),
    (lambda d: d["data"]["joints"].update(third_arm={"x": 0, "y": 0, "visible": True, "q": 1}), "unknown_joint"),
    (lambda d: d.update(t_recv_us=10), "impossible_time"),          # recibido antes del origen, mismo reloj
    (lambda d: d.update(frame_size=[0, 10]), "bad_frame_size"),
    (lambda d: d.update(schema="josvision.obs/9"), "unsupported_version"),
    (lambda d: d.pop("schema"), "missing_field"),
])
def test_rejections_are_diagnosable(mutate, code):
    d = json.loads(dumps(pose().to_dict()))
    mutate(d)
    with pytest.raises(ContractError) as ei:
        # NaN solo llega por vía Python (JSON estricto lo rechaza antes)
        Observation.from_dict(d)
    assert ei.value.code == code
    if code == "unsupported_version":
        assert isinstance(ei.value, UnsupportedVersion)


def test_strict_json_rejects_nan_and_garbage():
    with pytest.raises(ContractError) as e1:
        loads('{"x": NaN}')
    assert e1.value.code == "non_finite_number"
    with pytest.raises(ContractError) as e2:
        loads("{not json")
    assert e2.value.code == "invalid_json"
    with pytest.raises(ContractError):
        dumps({"x": float("inf")})


def test_additive_unknown_fields_are_ignored_same_major():
    d = pose().to_dict()
    d["future_field"] = {"anything": 1}
    assert Observation.from_dict(d) == pose()


def test_different_clocks_do_not_trigger_ordering_check():
    # el recv en otro reloj no se compara con el origen
    assert pose(recv_clock="other", t_recv_us=1).t_recv_us == 1
