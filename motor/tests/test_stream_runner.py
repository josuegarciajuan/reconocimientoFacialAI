"""Tests del runner de stream (modos, guardas y estado)."""
from __future__ import annotations

import json

import pytest

from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_runner import (
    CameraSpec,
    StreamRunner,
    load_specs_from_json,
)


def _spec(cam="17", url="rtsp://user:secret@10.0.0.1/stream") -> CameraSpec:
    return CameraSpec(
        local_id=1,
        camera_id=cam,
        url=url,
        url_publica="rtsp://10.0.0.1/stream",
        fps=12,
        segundos_analizar=2,
        porcentaje_mov=60,
        dontCare=220,
        sensibilidad=1,
    )


def test_camera_spec_from_dict_and_public():
    spec = CameraSpec.from_dict({
        "cam": "24", "local_id": 1, "url_conexion": "rtsp://a:b@h/s",
        "url_publica": "rtsp://h/s", "fps": 10, "dontCare": 150,
    })
    assert spec.camera_id == "24" and spec.fps == 10 and spec.dontCare == 150
    pub = spec.public()
    assert "url" not in pub and pub["url_publica"] == "rtsp://h/s"


def test_load_specs_from_json(tmp_path):
    p = tmp_path / "cams.json"
    p.write_text(json.dumps([
        {"cam": "17", "url_conexion": "rtsp://h/1", "local_id": 1},
        {"cam": "24", "url_conexion": "rtsp://h/2", "local_id": 1},
    ]), encoding="utf-8")
    assert [s.camera_id for s in load_specs_from_json(str(p))] == ["17", "24"]
    assert [s.camera_id for s in load_specs_from_json(str(p), {"24"})] == ["24"]


def test_shadow_runner_builds_one_runtime_per_camera(tmp_path):
    runner = StreamRunner([_spec("17"), _spec("24")], mode="shadow",
                          spool_root=str(tmp_path))
    assert len(runner.runtimes) == 2
    st = runner.status()
    assert st["mode"] == "shadow"
    assert [c["camera_id"] for c in st["cameras"]] == ["17", "24"]
    assert st["spool"]["pending"] == 0


def test_shadow_never_leaks_credentials_in_status(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    text = json.dumps(runner.status())
    assert "secret" not in text
    assert "url_conexion" not in text


def test_authority_rejected_when_legacy_running(tmp_path):
    with pytest.raises(RuntimeError):
        StreamRunner([_spec()], mode="authority", spool_root=str(tmp_path),
                     legacy_check=lambda: True)


def test_authority_uses_real_spool(tmp_path):
    runner = StreamRunner([_spec()], mode="authority", spool_root=str(tmp_path),
                          legacy_check=lambda: False)
    assert (tmp_path / "pending").is_dir()
    assert (tmp_path / "applied").is_dir()


def test_authority_builds_clip_writer(tmp_path):
    runner = StreamRunner([_spec()], mode="authority",
                          spool_root=str(tmp_path / "spool"),
                          clip_root=str(tmp_path / "clips"),
                          legacy_check=lambda: False)
    assert runner.clip_writer is not None
    st = runner.status()
    assert st["clips"]["max_queue"] >= 1


def test_authority_prewarm_can_be_disabled(tmp_path):
    runner = StreamRunner([_spec()], mode="authority", spool_root=str(tmp_path),
                          inference=True, prewarm=False,
                          legacy_check=lambda: False)
    assert runner.prewarm is False
    assert runner.warmup_s >= 60.0


def test_status_includes_health(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    st = runner.status()
    assert st["health"]["state"] in ("ok", "degraded", "critical")
    assert isinstance(st["health"]["reasons"], list)
    assert "restart_required" in st["health"]


def test_status_exposes_stop_reason(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    assert runner.status()["lifecycle"]["stop_reason"] is None
    runner.stop_reason = "health: todas las cámaras sin frames"
    assert "cámaras" in runner.status()["lifecycle"]["stop_reason"]


def test_broker_bounds_are_configurable(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path),
                          broker_max_items=12, broker_max_per_camera=1,
                          max_frame_age_s=17.0)
    st = runner.status()["broker"]
    assert st["max_items"] == 12
    assert st["max_per_camera"] == 1
    assert st["max_frame_age_s"] == 17.0


def test_shadow_has_no_clip_writer(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    assert runner.clip_writer is None
    assert runner.status()["clips"] is None


def test_crossing_tracker_built_when_lines_exist(tmp_path):
    from motor.cruces import Line

    runner = StreamRunner(
        [_spec()], mode="shadow", spool_root=str(tmp_path),
        lines_provider=lambda cam: [Line(320, 0, 320, 480, "L1")],
    )
    assert runner.runtimes[0].crossing_tracker is not None
    assert runner.status()["crossings"]["enabled"] is True
    assert runner.status()["crossings"]["lines"] == 1


def test_no_crossing_tracker_without_provider(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    assert runner.runtimes[0].crossing_tracker is None
    assert runner.status()["crossings"]["enabled"] is False


class FakeWriter:
    """Escritor falso: registra las entregas sin tocar disco ni BD."""

    def __init__(self):
        self.items = []
        self.errors = 0

    def submit(self, crossing, frame):
        self.items.append(crossing)
        return True

    def stop(self):
        pass

    def stats(self):
        return {"pending": 0, "enqueued": len(self.items), "saved": len(self.items),
                "errors": self.errors, "dropped": 0, "max_queue": 32}


def test_crossings_persisted_only_in_authority(tmp_path):
    from motor.core.stream_crossings import StreamCrossing
    from motor.cruces import Line

    sc = StreamCrossing("17", Line(1, 0, 1, 10, "L1"), 1, 2.0, 3.0, 1000.0)
    writer = FakeWriter()

    auth = StreamRunner(
        [_spec()], mode="authority", spool_root=str(tmp_path / "a"),
        legacy_check=lambda: False, lines_provider=lambda cam: [],
        crossing_writer=writer,
    )
    auth._on_crossings("17", [sc], object(), 1000.0)
    assert auth.crossings_total == 1
    assert len(writer.items) == 1
    assert auth.status()["crossings"]["saved"] == 1

    shadow = StreamRunner(
        [_spec()], mode="shadow", spool_root=str(tmp_path / "s"),
        lines_provider=lambda cam: [],
    )
    assert shadow.crossing_writer is None
    shadow._on_crossings("17", [sc], object(), 1000.0)
    assert shadow.crossings_total == 1
    assert len(writer.items) == 1       # shadow no escribe evidencia


def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        StreamRunner([_spec()], mode="turbo")


def test_on_candidate_counts_accept_and_duplicate(tmp_path):
    import time as _t

    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    now = _t.time()
    buf = StreamRingBuffer()
    buf.push(0, now, b"j" * 10, quality=0.0)
    buf.pin(0)

    class W:
        buffer = buf
        def release_candidate(self, c):
            buf.unpin(c.frame_idx)

    from motor.core.pipeline_contracts import FrameCandidate
    c = FrameCandidate(candidate_id="evt:c0", event_id="evt", local_id=1,
                       camera_id="17", frame_idx=0, frame_ts=now, bucket_idx=0)
    w = W()
    runner._on_candidate(w, c)
    runner._on_candidate(w, c)          # duplicado
    assert runner.accepted == 1
    assert runner.duplicates == 1


def test_shadow_candidates_are_completed_and_released(tmp_path):
    import time as _t

    now = _t.time()
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    buf = StreamRingBuffer()
    for i in range(2):
        buf.push(i, now + i, b"j" * 10)
        buf.pin(i)

    class W:
        buffer = buf
        released = []
        def release_candidate(self, c):
            self.released.append(c.candidate_id)
            buf.unpin(c.frame_idx)

    from motor.core.pipeline_contracts import FrameCandidate
    w = W()
    for i in range(2):
        c = FrameCandidate(candidate_id=f"evt:c{i}", event_id="evt", local_id=1,
                           camera_id="17", frame_idx=i, frame_ts=now + i, bucket_idx=i)
        runner._on_candidate(w, c)
    assert runner.accepted == 2
    assert sorted(w.released) == ["evt:c0", "evt:c1"]
    assert runner.broker.pending() == 0
    assert buf.stats()["pinned"] == 0


def test_on_event_closed_counts_kept_evidence(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    buf = StreamRingBuffer()
    buf.push(0, 1000.0, b"j" * 10)
    buf.pin(0)

    class W:
        buffer = buf
        def release_candidate(self, c):
            buf.unpin(c.frame_idx)

    from motor.core.pipeline_contracts import FrameCandidate
    c = FrameCandidate(candidate_id="evt:c0", event_id="evt", local_id=1,
                       camera_id="17", frame_idx=0, frame_ts=1000.0, bucket_idx=0)
    runner._on_event_closed(W(), {"event_id": "evt", "keep_evidence": True,
                                  "reasons": ("face",), "candidates": [c]})
    assert runner.events == 1
    assert runner.events_kept == 1
