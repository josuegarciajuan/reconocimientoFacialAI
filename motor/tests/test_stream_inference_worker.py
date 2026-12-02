"""Tests del consumidor de inferencia (sin modelo ni RTSP)."""
from __future__ import annotations

import dataclasses
import os
from types import SimpleNamespace

import numpy as np

from motor.core.config import Config
from motor.core.pipeline_contracts import FrameCandidate
from motor.stream_inference_worker import InferenceWorker, file_publisher


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


class FakeStore:
    def persons(self):
        return ["P1"]

    def person(self, cod):
        return {"encodings": [_unit([1, 0, 0, 0])], "poses": [None]}

    def person_encodings(self, cod):
        return np.asarray([_unit([1, 0, 0, 0])], dtype=np.float32)


class FakeBroker:
    def __init__(self, items):
        self.items = list(items)
        self.completed = []

    def pop(self):
        return self.items.pop(0) if self.items else None

    def complete(self, c):
        self.completed.append(c.candidate_id)

    def pending(self):
        return len(self.items)


class FakeSupervisor:
    def __init__(self):
        self.completed = []

    def complete_with(self, release, candidate):
        self.completed.append(candidate.candidate_id)
        release(candidate)


class FakeSink:
    def __init__(self, status="applied"):
        self.calls = []
        self.status = status

    def apply(self, d):
        self.calls.append(d)
        return self.status


class FakeReview:
    def __init__(self):
        self.items = []

    def upsert(self, obs):
        self.items.append(obs)
        return (None, "created")


def _cand(cid="evt:c0", frame_idx=0):
    return FrameCandidate(candidate_id=cid, event_id="evt", local_id=1,
                          camera_id="17", frame_idx=frame_idx, frame_ts=1000.0,
                          bucket_idx=0)


@dataclasses.dataclass
class FakeFace:
    embedding: list
    bbox: tuple = (0, 0, 4, 4)
    det_score: float = 0.9


def _worker(tmp_path, *, faces, sink=None, review=None, analyze_error=False):
    broker = FakeBroker([_cand()])
    sup = FakeSupervisor()
    released = []

    def analyze(_img):
        if analyze_error:
            raise RuntimeError("modelo caído")
        return faces

    w = InferenceWorker(
        broker=broker, supervisor=sup,
        buffer_for=lambda c: SimpleNamespace(jpeg=b"jpeg"),
        release=lambda c: released.append(c.candidate_id),
        store=FakeStore(), cfg=Config(), sink=sink, review_store=review,
        generation="g1", local_id=1, review_root=str(tmp_path),
        analyze_fn=analyze,
        decode_fn=lambda j: "img",
        crop_fn=lambda img, f: b"crop",
        encode_fn=lambda img: b"cropbytes",
    )
    w._released = released  # type: ignore[attr-defined]
    return w, broker, sup


def test_match_publishes_and_releases(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([1, 0, 0, 0]))],
                             sink=sink, review=review)
    assert w.process_once() == 1
    assert len(sink.calls) == 1
    assert sink.calls[0]["person"] == "P1"
    assert sink.calls[0]["generation"] == "g1"
    assert review.items == []
    assert sup.completed == ["evt:c0"]
    assert w.matches == 1


def test_unknown_goes_to_review_with_file(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([0, 1, 0, 0]))],
                             sink=sink, review=review)
    assert w.process_once() == 1
    assert sink.calls == []
    assert len(review.items) == 1
    obs = review.items[0]
    assert obs["local_id"] == 1 and obs["camera_id"] == "17"
    f = os.path.join(str(tmp_path), "motor", "revision", "1", "17", obs["file"])
    assert os.path.isfile(f)
    assert w.reviews == 1


def test_no_faces_completes_candidate(tmp_path):
    sink = FakeSink()
    review = FakeReview()
    w, broker, sup = _worker(tmp_path, faces=[], sink=sink, review=review)
    assert w.process_once() == 0
    assert sink.calls == [] and review.items == []
    assert sup.completed == ["evt:c0"]


def test_analyze_error_is_counted_and_releases(tmp_path):
    w, broker, sup = _worker(tmp_path, faces=[], analyze_error=True)
    assert w.process_once() == 0
    assert w.errors == 1
    assert sup.completed == ["evt:c0"]


def test_duplicate_publish_status_does_not_count_match(tmp_path):
    sink = FakeSink(status="duplicate")
    w, broker, sup = _worker(tmp_path, faces=[FakeFace(_unit([1, 0, 0, 0]))],
                             sink=sink, review=FakeReview())
    w.process_once()
    assert len(sink.calls) == 1
    assert w.matches == 0


def test_file_publisher_writes_album(tmp_path):
    pub = file_publisher(str(tmp_path))
    pub({"person": "P1", "camera_id": "17", "local_id": 1, "event_id": "evt",
         "crop": b"jpgdata"})
    d = tmp_path / "motor" / "caras" / "1" / "17" / "P1"
    files = list(d.glob("*.jpg"))
    assert len(files) == 1 and files[0].read_bytes() == b"jpgdata"
