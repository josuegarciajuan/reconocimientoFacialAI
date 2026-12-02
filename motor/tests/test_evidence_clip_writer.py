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
