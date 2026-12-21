"""Tests del runner de stream (modos, guardas y estado)."""
from __future__ import annotations

import json

import pytest

from motor.core.stream_buffer import StreamRingBuffer
from motor.stream_runner import (
    CameraSpec,
    StreamRunner,
    is_supported_stream_url,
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


def test_supported_stream_url_accepts_rtsp_and_http_mjpeg():
    assert is_supported_stream_url("rtsp://h/stream")
    assert is_supported_stream_url("http://127.0.0.1:8111/camaraip/stream?camera=esp32-oficina")
    assert is_supported_stream_url("https://cam.local/mjpeg")
    assert not is_supported_stream_url("file:///tmp/x.mp4")
    assert not is_supported_stream_url("")


def test_camera_spec_from_dict_and_public():
    spec = CameraSpec.from_dict({
        "cam": "24", "local_id": 1, "url_conexion": "rtsp://a:b@h/s",
        "url_publica": "rtsp://h/s", "fps": 10, "dontCare": 150,
    })
    assert spec.camera_id == "24" and spec.fps == 10 and spec.dontCare == 150
    pub = spec.public()
    assert "url" not in pub and "url_publica" not in pub
    assert pub["stream_profile"] == {"channel": "", "subtype": ""}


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


def test_authority_builds_clip_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("RF_VIDEOS_ENABLED", "1")
    runner = StreamRunner([_spec()], mode="authority",
                          spool_root=str(tmp_path / "spool"),
                          clip_root=str(tmp_path / "clips"),
                          legacy_check=lambda: False)
    assert runner.clip_writer is not None
    st = runner.status()
    assert st["clips"]["max_queue"] >= 1


def test_authority_no_clip_writer_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("RF_VIDEOS_ENABLED", raising=False)
    runner = StreamRunner([_spec()], mode="authority",
                          spool_root=str(tmp_path / "spool"),
                          clip_root=str(tmp_path / "clips"),
                          legacy_check=lambda: False)
    assert runner.clip_writer is None
    assert runner.status()["clips"] is None
    assert not (tmp_path / "clips").exists()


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


# --------------------------------------------------- backend de captura

def test_perfil_del_stream_sin_host_ni_credenciales():
    spec = CameraSpec(
        local_id=1, camera_id="22",
        url="rtsp://user:secret@10.0.0.9:554/cam/realmonitor?channel=1&subtype=1",
    )
    perfil = spec.stream_profile()
    assert perfil == {"channel": "1", "subtype": "1"}
    assert "10.0.0.9" not in str(spec.public())
    assert "secret" not in str(spec.public())


def test_backend_thread_por_defecto(tmp_path):
    runner = StreamRunner([_spec("17")], mode="shadow", spool_root=str(tmp_path))
    assert runner.capture_backend == "thread"
    assert runner.usa_captura_aislada("17") is False


def test_backend_hybrid_aisla_solo_las_indicadas(tmp_path, monkeypatch):
    import motor.core.stream_capture as sc
    import motor.stream_capture_isolated as iso

    class FakeIso:
        def __init__(self, url, **kw):
            self.kind = "isolated"
            self.rtsp_transport = kw.get("rtsp_transport")
            self.n_threads = kw.get("n_threads")

        def stop(self):
            pass

    class FakeLast:
        def __init__(self, url, **kw):
            self.kind = "thread"
            self.rtsp_transport = kw.get("rtsp_transport")
            self.n_threads = kw.get("n_threads")

        def stop(self):
            pass

    monkeypatch.setattr(iso, "IsolatedFrameCapture", FakeIso)
    monkeypatch.setattr(sc, "LatestFrameCapture", FakeLast)
    runner = StreamRunner(
        [_spec("17"), _spec("24")], mode="shadow", spool_root=str(tmp_path),
        capture_backend="hybrid", isolated_cameras=["17"])
    assert runner.usa_captura_aislada("17") is True
    assert runner.usa_captura_aislada("24") is False
    f17 = runner._make_capture_factory(runner.runtimes[0].spec)
    f24 = runner._make_capture_factory(runner.runtimes[1].spec)
    assert f17("rtsp://h/1", 1000, 1000).kind == "isolated"
    assert f24("rtsp://h/2", 1000, 1000).kind == "thread"


def test_backend_invalido_rechazado(tmp_path):
    with pytest.raises(ValueError):
        StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path),
                     capture_backend="turbo")


def test_arranque_escalonado_reparte_y_es_estable(tmp_path):
    specs = [_spec(str(i)) for i in (15, 16, 17, 18, 19, 20, 21, 22, 23, 24)]
    runner = StreamRunner(specs, mode="shadow", spool_root=str(tmp_path),
                          startup_spread_s=10.0)
    offsets = [runner._startup_offset(str(i)) for i in (15, 16, 17)]
    offsets2 = [runner._startup_offset(str(i)) for i in (15, 16, 17)]
    assert offsets == offsets2
    assert all(0.0 <= o <= 10.0 for o in offsets)


def test_status_incluye_metricas_de_captura(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))
    cam = runner.status()["cameras"][0]
    assert "capture" in cam and isinstance(cam["capture"], dict)


def test_estado_final_durante_parada_no_es_fallo_de_workers(tmp_path):
    runner = StreamRunner([_spec()], mode="shadow", spool_root=str(tmp_path))

    class Worker:
        def stats(self):
            return {"pending": 0, "processed": 0}

        def health(self):
            return {"heartbeat_age_s": 1.0}

        def facezones_status(self):
            return {}

    runner.inference_worker = Worker()
    hilo = __import__("threading").Thread(target=lambda: None)
    runner._inference_threads = [hilo]
    runner._stopping = True
    assert "workers" not in runner._inference_status()
    runner._stopping = False
    hilo.start()
    hilo.join()
    workers = runner._inference_status()["workers"]
    assert workers["threads"] == 1 and workers["alive"] == 0


def _spec_local(cam: str, local: int) -> CameraSpec:
    return CameraSpec(local_id=local, camera_id=cam,
                      url=f"rtsp://h/{cam}", url_publica=f"rtsp://h/{cam}")


def test_runner_aborta_con_locales_mezclados(tmp_path):
    """Spec 47: un proceso = un local. Cámaras de dos locales sin --local abortan."""
    with pytest.raises(RuntimeError, match="varios locales"):
        StreamRunner([_spec_local("1", 1), _spec_local("2", 2)],
                     mode="shadow", spool_root=str(tmp_path))


def test_runner_acepta_local_forzado(tmp_path):
    """Con forced_local_id las cámaras del local pedido arrancan sin mezclar."""
    runner = StreamRunner([_spec_local("1", 2), _spec_local("2", 2)],
                          mode="shadow", spool_root=str(tmp_path),
                          forced_local_id=2)
    assert runner._forced_local == 2
    assert len(runner.runtimes) == 2


def test_runner_forzado_rechaza_camara_de_otro_local(tmp_path):
    with pytest.raises(RuntimeError, match="locales mezclados"):
        StreamRunner([_spec_local("1", 2), _spec_local("2", 1)],
                     mode="shadow", spool_root=str(tmp_path),
                     forced_local_id=2)
