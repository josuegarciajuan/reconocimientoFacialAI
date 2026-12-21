"""Tests del escritor de clips de evidencia y su retención."""
from __future__ import annotations

import os

from motor.core.retention import cleanup_files
from motor.evidence_clip_writer import ClipJob, ClipWriter


def _job(clip_id="c1", n=3):
    frames = [(i, 1000.0 + i, b"jpeg") for i in range(n)]
    return ClipJob(clip_id=clip_id, local_id=1, camera_id="17",
                   event_id="evt", frames=frames)


def _encoder_ok(_job, tmp):
    with open(tmp, "wb") as fh:
        fh.write(b"mp4data")
    return True


def _encoder_fail(_job, tmp):
    return False


def test_submit_and_drain_writes_clip(tmp_path):
    w = ClipWriter(str(tmp_path), encoder=_encoder_ok)
    assert w.submit(_job()) is True
    assert w.drain() == 1
    out = tmp_path / "1" / "17" / "c1.mp4"
    assert out.is_file()
    assert os.path.isfile(str(out) + ".json")
    assert w.stats()["encoded"] == 1


def test_queue_full_drops(tmp_path):
    w = ClipWriter(str(tmp_path), encoder=_encoder_ok, max_queue=1)
    assert w.submit(_job("a")) is True
    assert w.submit(_job("b")) is False
    assert w.stats()["dropped"] == 1


def test_default_encoder_skips_frames_without_jpeg(tmp_path):
    """El búfer entrega frames sin JPEG (`b""`): no deben tumbar el clip.

    Era la causa de que hubiera 0 clips codificados y decenas de fallos: el
    `imdecode` de un búfer vacío lanzaba y el clip entero se descartaba.
    """
    import pytest

    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")

    from motor.evidence_clip_writer import _default_encoder

    ok, buf = cv2.imencode(".jpg", np.zeros((120, 160, 3), np.uint8))
    assert ok
    jpeg = buf.tobytes()
    frames = [(0, 1000.0, b""), (1, 1000.5, jpeg), (2, 1001.0, b""),
              (3, 1001.5, jpeg)]
    job = ClipJob(clip_id="mixto", local_id=1, camera_id="17",
                  event_id="evt", frames=frames, fps=2)
    out = tmp_path / "mixto.mp4"
    assert _default_encoder(job, str(out)) is True
    assert out.is_file() and out.stat().st_size > 0


def test_default_encoder_without_any_jpeg_fails_cleanly(tmp_path):
    from motor.evidence_clip_writer import _default_encoder

    job = ClipJob(clip_id="vacio", local_id=1, camera_id="17",
                  event_id="evt", frames=[(0, 1000.0, b"")], fps=2)
    assert _default_encoder(job, str(tmp_path / "vacio.mp4")) is False


def test_encoder_failure_counts_and_leaves_no_file(tmp_path):
    w = ClipWriter(str(tmp_path), encoder=_encoder_fail)
    w.submit(_job())
    assert w.drain() == 1
    assert w.stats()["failed"] == 1
    assert not (tmp_path / "1" / "17" / "c1.mp4").exists()


def test_drain_is_idempotent_for_existing_clip(tmp_path):
    calls = {"n": 0}

    def enc(job, tmp):
        calls["n"] += 1
        return _encoder_ok(job, tmp)

    w = ClipWriter(str(tmp_path), encoder=enc)
    w.submit(_job())
    w.drain()
    w.submit(_job())
    w.drain()
    assert calls["n"] == 1
    assert len(list((tmp_path / "1" / "17").glob("*.mp4"))) == 1


def test_cleanup_respects_age_and_references(tmp_path):
    w = ClipWriter(str(tmp_path), encoder=_encoder_ok, retention_days=7)
    for name in ("old", "ref", "new"):
        w.submit(_job(name))
    w.drain()
    d = tmp_path / "1" / "17"
    old = d / "old.mp4"
    ref = d / "ref.mp4"
    os.utime(old, (1000, 1000))
    os.utime(ref, (1000, 1000))
    now = 1000 + 8 * 86400
    res = w.cleanup(is_referenced=lambda p: p.endswith("ref.mp4"), now=now)
    assert res["count"] == 1
    assert not old.exists()
    assert ref.exists()
    assert (d / "new.mp4").exists()


def test_cleanup_files_dry_run(tmp_path):
    d = tmp_path / "x"
    d.mkdir()
    f = d / "a.mp4"
    f.write_bytes(b"1234")
    os.utime(f, (1000, 1000))
    res = cleanup_files(str(d), max_age_s=10, suffixes=(".mp4",), dry_run=True,
                        now=2000)
    assert res["count"] == 1 and f.exists()


def test_retention_default_4_days_y_frames_dump(tmp_path):
    """D1 V4.3: retención por defecto 4 días; borra .mp4, sidecar y carpeta
    de fotogramas volcados; nunca toca lo más nuevo que 4 días."""
    w = ClipWriter(str(tmp_path), encoder=_encoder_ok, frames_dump=2)
    assert w.retention_s == 4 * 86400.0
    job = ClipJob(clip_id="viejo", local_id=1, camera_id="17", event_id="evt",
                  frames=[(0, 1000.0, b"jpg0"), (1, 1001.0, b"jpg1")])
    w.submit(job)
    w.drain()
    w.submit(ClipJob(clip_id="nuevo", local_id=1, camera_id="17",
                     event_id="evt2", frames=[(0, 2000.0, b"jpg")]))
    w.drain()
    d = tmp_path / "1" / "17"
    old_mp4 = d / "viejo.mp4"
    old_dir = d / "viejo"
    old_side = d / "viejo.mp4.json"
    assert old_mp4.exists() and old_side.exists() and old_dir.is_dir()
    old_ts = 1_000_000.0
    os.utime(old_mp4, (old_ts, old_ts))
    os.utime(old_side, (old_ts, old_ts))
    os.utime(old_dir, (old_ts, old_ts))
    new_mp4 = d / "nuevo.mp4"
    new_ts = old_ts + 3 * 86400.0
    os.utime(new_mp4, (new_ts, new_ts))
    now = old_ts + 4 * 86400.0 + 10.0
    res = w.cleanup(now=now)
    assert not old_mp4.exists() and not old_side.exists()
    assert not old_dir.exists()
    assert new_mp4.exists()
    assert res["count"] == 1


def test_cleanup_batch_bounded_and_oldest_first(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    files = []
    for i in range(10):
        f = d / f"c{i}.mp4"
        f.write_bytes(b"x")
        ts = 1000.0 + i
        os.utime(f, (ts, ts))
        files.append(f)
    res = cleanup_files(str(d), max_age_s=10, suffixes=(".mp4",), now=2000,
                        max_files=3)
    assert res["count"] == 3 and res["truncated"] is True
    assert not files[0].exists() and not files[2].exists()
    assert files[3].exists()
    res2 = cleanup_files(str(d), max_age_s=10, suffixes=(".mp4",), now=2000,
                         max_files=100)
    assert res2["count"] == 7 and res2["truncated"] is False


def test_cleanup_time_budget_zero_removes_all(tmp_path):
    d = tmp_path / "t"
    d.mkdir()
    f = d / "a.mp4"
    f.write_bytes(b"x")
    os.utime(f, (100, 100))
    res = cleanup_files(str(d), max_age_s=10, now=200, time_budget_s=0)
    assert res["count"] == 1 and res["truncated"] is False
