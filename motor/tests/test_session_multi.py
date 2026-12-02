"""Tests de la sesión de reconocimiento: multiidentidad y reconstrucción."""
from __future__ import annotations

import numpy as np

from motor.core.pipeline_contracts import (
    BoundingBox,
    CameraRef,
    FaceDetection,
    InstanceRef,
    ResultKind,
    UnitResult,
)
from motor.core.recognition_session import RecognitionSession, SessionKey


def _unit(v) -> list[float]:
    a = np.asarray(v, dtype=np.float32)
    return (a / np.linalg.norm(a)).tolist()


def _face(idx: int, emb, quality: float = 0.5) -> FaceDetection:
    return FaceDetection(
        detection_id=f"d{idx}", frame_idx=idx, frame_ts=1000.0 + idx,
        bbox=BoundingBox(idx, idx, idx + 10, idx + 10), keypoints={},
        confidence=0.9, embedding=emb, quality_score=quality,
        sharpness=quality * 100, is_profile=None,
    )


def _result(faces, kind=ResultKind.TEMPRANO) -> UnitResult:
    return UnitResult(
        unit_id="u1",
        instance=InstanceRef(instance="rf", run_generation="g1"),
        trace_id="t", kind=kind, generated_at=1000.0,
        faces=list(faces), bodies=[], candidates=[], artifacts={}, metrics={},
        event_id="evt", local_id=1, camera_id="17",
    )


def _key() -> SessionKey:
    return SessionKey(
        camera=CameraRef(instance=InstanceRef("rf", "g1"), local_id=1, camera_id="17"),
        event_id="evt",
    )


def test_same_person_is_one_cluster():
    a = _unit([1, 0, 0, 0])
    b = _unit([0.98, 0.1, 0, 0])
    s = RecognitionSession(_key())
    s.add_many([_result([_face(0, a, 0.4)]), _result([_face(1, b, 0.8)])])
    assert len(s.clusters) == 1


def test_two_people_are_two_clusters():
    a = _unit([1, 0, 0, 0])
    b = _unit([0, 1, 0, 0])
    s = RecognitionSession(_key())
    s.add_many([_result([_face(0, a), _face(1, b)])])
    assert len(s.clusters) == 2


def test_best_face_is_highest_quality():
    a = _unit([1, 0, 0, 0])
    b = _unit([0.99, 0.1, 0, 0])
    s = RecognitionSession(_key())
    s.add_many([_result([_face(0, a, 0.2), _face(1, b, 0.9)])])
    cluster = s.clusters[0]
    best = s.best_face(cluster)
    assert best is not None and best.quality_score == 0.9


def test_clusters_summary_shape():
    s = RecognitionSession(_key())
    s.add_many([_result([_face(0, _unit([1, 0, 0, 0]), 0.7)])])
    summary = s.clusters_summary()
    assert summary and set(summary[0]) >= {
        "cluster_id", "size", "best_quality", "best_frame_idx", "best_frame_ts"}


def test_reconstruct_from_results():
    a = _unit([1, 0, 0, 0])
    results = [_result([_face(0, a, 0.6)]), _result([_face(1, a, 0.8)])]
    s = RecognitionSession.reconstruct(_key(), results)
    assert s.stats()["units"] == 2
    assert len(s.clusters) == 1
    summary = s.clusters_summary()
    assert summary[0]["size"] == 2
    assert summary[0]["best_quality"] == 0.8
