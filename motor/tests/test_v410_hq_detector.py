#!/usr/bin/env python3
"""RF V4.10 — D01: el detector HQ debe ejecutarse con la configuración REAL.

Defecto V4.9 reproducido:
  - worker.det_size_high = (1280, 1280) (tupla);
  - stream_runner._hq_history_analyzer hacía `int((1280, 1280))` -> TypeError;
  - `except Exception: return []` lo convertía en "sin caras".
Resultado: detector_calls == 0 aunque hubiera frames elegibles.

Estas pruebas fijan:
  * normalización sin `int(tuple)`;
  * `_analyze_generic` acepta int y tupla;
  * `_face_dict` con numpy.ndarray (sin "truth value ambiguous");
  * el analizador histórico devuelve resultado TIPADO y NO confunde error con
    "sin caras";
  * MainHistoryService cuenta llamadas reales al detector y errores aparte.
"""
import types

import numpy as np
import pytest

from motor.core.hq_history import (
    DETECTOR_INTERNAL_ERROR,
    DETECTOR_INVALID_CONFIG,
    DETECTOR_OK_EMPTY,
    DETECTOR_OK_FACES,
    DETECTOR_UNAVAILABLE,
    InvalidDetectorSize,
    MainHistoryService,
    PassRequest,
    _face_dict,
    detector_outcome,
    detector_size_scalar,
    is_detector_error,
    normalize_detector_size,
)


class _Face:
    def __init__(self, bbox, det_score=0.9, pose=None):
        self.bbox = bbox
        self.det_score = det_score
        self.pose = pose


class _FakeProvider:
    """Proveedor de inferencia que registra las llamadas reales."""

    def __init__(self):
        self.calls = []

    def analyze(self, img, det_size=640, min_score=0.3):
        self.calls.append(int(det_size))
        return [_Face([10, 10, 50, 50], 0.95)]


# ---------------------------------------------------------------------------
# Normalización del tamaño de detector
# ---------------------------------------------------------------------------

def test_normalize_int_tuple_list():
    assert normalize_detector_size(1280) == (1280, 1280)
    assert normalize_detector_size((1280, 1280)) == (1280, 1280)
    assert normalize_detector_size([640, 640]) == (640, 640)
    assert detector_size_scalar((1280, 1280)) == 1280
    assert detector_size_scalar(640) == 640


@pytest.mark.parametrize("bad", [None, True, "1280", (1280,), (1280, 1280, 1),
                                 (0, 1280), (-5, 1280), (1.5, 2.5)])
def test_normalize_invalid_raises(bad):
    with pytest.raises(InvalidDetectorSize):
        normalize_detector_size(bad)


def test_detector_size_scalar_rejects_non_square():
    with pytest.raises(InvalidDetectorSize):
        detector_size_scalar((1280, 720))


def test_no_int_tuple_bug():
    """Reproduce el defecto V4.9: int((1280,1280)) lanzaba TypeError."""
    with pytest.raises(TypeError):
        int((1280, 1280))  # noqa: F841 — comportamiento del defecto original
    # La normalización lo resuelve sin ambigüedad.
    assert detector_size_scalar((1280, 1280)) == 1280


# ---------------------------------------------------------------------------
# Worker._analyze_generic con el tipo REAL de det_size_high
# ---------------------------------------------------------------------------

def _worker_with(provider):
    from motor.stream_inference_worker import InferenceWorker
    w = InferenceWorker.__new__(InferenceWorker)
    w.det_size_high = (1280, 1280)
    w.det_size_low = (640, 640)
    w.analyze_fn_generic = (
        lambda img, ds, ms, p=provider: p.analyze(img, det_size=ds,
                                                  min_score=ms))
    return w


def test_worker_analyze_generic_accepts_tuple_det_size():
    prov = _FakeProvider()
    w = _worker_with(prov)
    faces = w._analyze_generic(np.zeros((8, 8, 3), dtype=np.uint8),
                               (1280, 1280), 0.3)
    assert len(faces) == 1
    assert prov.calls == [1280]


def test_worker_analyze_generic_accepts_int_det_size():
    prov = _FakeProvider()
    w = _worker_with(prov)
    faces = w._analyze_generic(np.zeros((8, 8, 3), dtype=np.uint8), 640, 0.3)
    assert len(faces) == 1
    assert prov.calls == [640]


def test_worker_analyze_generic_rejects_invalid_det_size():
    prov = _FakeProvider()
    w = _worker_with(prov)
    with pytest.raises(InvalidDetectorSize):
        w._analyze_generic(np.zeros((8, 8, 3), dtype=np.uint8), (1280, 720), 0.3)
    assert prov.calls == []  # nunca llama con configuración ambigua


# ---------------------------------------------------------------------------
# _face_dict con numpy.ndarray (defecto "truth value is ambiguous")
# ---------------------------------------------------------------------------

def test_face_dict_with_numpy_bbox():
    f = _Face(np.array([10.0, 20.0, 110.0, 120.0]), det_score=0.87)
    d = _face_dict(f)
    assert d["bbox"] == [10.0, 20.0, 110.0, 120.0]
    assert abs(d["det_score"] - 0.87) < 1e-9


def test_face_dict_with_numpy_dict_bbox():
    f = {"bbox": np.array([1, 2, 3, 4]), "det_score": 0.5}
    d = _face_dict(f)
    assert d["bbox"] == [1.0, 2.0, 3.0, 4.0]


def test_face_dict_with_tuple_bbox_and_pose():
    f = _Face((5, 6, 7, 8), det_score=0.6, pose=(0.1, -0.2, 0.3))
    d = _face_dict(f)
    assert d["bbox"] == [5.0, 6.0, 7.0, 8.0]
    assert d["yaw"] == pytest.approx(0.1)
    assert d["pitch"] == pytest.approx(-0.2)


# ---------------------------------------------------------------------------
# Analizador histórico del runner: resultado TIPADO, no oculta errores
# ---------------------------------------------------------------------------

def _runner_self(worker):
    return types.SimpleNamespace(inference_worker=worker)


def test_runner_analyzer_returns_typed_faces():
    from motor.stream_runner import StreamRunner
    prov = _FakeProvider()
    w = _worker_with(prov)
    res = StreamRunner._hq_history_analyzer(_runner_self(w),
                                            np.zeros((16, 16, 3), np.uint8))
    assert isinstance(res, dict)
    assert res["status"] == DETECTOR_OK_FACES
    assert len(res["faces"]) == 1
    assert prov.calls == [1280]  # el detector SÍ se ejecutó


def test_runner_analyzer_empty_is_ok_empty_not_error():
    from motor.stream_runner import StreamRunner
    prov = types.SimpleNamespace(analyze=lambda img, det_size=640, min_score=0.3: [])
    w = _worker_with(prov)
    res = StreamRunner._hq_history_analyzer(_runner_self(w),
                                            np.zeros((16, 16, 3), np.uint8))
    assert res["status"] == DETECTOR_OK_EMPTY
    assert res["faces"] == []


def test_runner_analyzer_error_is_not_empty():
    from motor.stream_runner import StreamRunner

    def boom(img, det_size=640, min_score=0.3):
        raise RuntimeError("ipc roto")
    prov = types.SimpleNamespace(analyze=boom)
    w = _worker_with(prov)
    res = StreamRunner._hq_history_analyzer(_runner_self(w),
                                            np.zeros((16, 16, 3), np.uint8))
    assert res["status"] == DETECTOR_INTERNAL_ERROR
    assert is_detector_error(res["status"])
    assert res["status"] != DETECTOR_OK_EMPTY


def test_runner_analyzer_no_worker_is_unavailable():
    from motor.stream_runner import StreamRunner
    res = StreamRunner._hq_history_analyzer(_runner_self(None),
                                            np.zeros((16, 16, 3), np.uint8))
    assert res["status"] == DETECTOR_UNAVAILABLE


def test_runner_analyzer_invalid_config():
    from motor.stream_runner import StreamRunner
    prov = _FakeProvider()
    w = _worker_with(prov)
    w.det_size_high = (1280, 720)  # no cuadrado (worker real no lo genera)
    res = StreamRunner._hq_history_analyzer(_runner_self(w),
                                            np.zeros((16, 16, 3), np.uint8))
    assert res["status"] == DETECTOR_INVALID_CONFIG
    assert prov.calls == []


# ---------------------------------------------------------------------------
# MainHistoryService._run_analyzer: llamadas reales vs errores
# ---------------------------------------------------------------------------

def _svc():
    return MainHistoryService(cfg=None, start_worker=False,
                              analyzer=lambda img: [])


def test_service_counts_detector_calls_and_faces():
    svc = MainHistoryService(start_worker=False)
    calls = []

    def analyzer(img):
        calls.append(1)
        return [_Face([1, 1, 10, 10])]

    status, faces = svc._run_analyzer(analyzer, object())
    assert status == DETECTOR_OK_FACES
    assert len(faces) == 1
    assert svc.counters["hq_detector_calls"] == 1
    assert svc.counters["hq_detector_ok_faces"] == 1
    assert svc.counters["hq_detector_errors"] == 0
    assert len(calls) == 1


def test_service_error_not_counted_as_empty():
    svc = MainHistoryService(start_worker=False)

    def analyzer(img):
        raise RuntimeError("detector caido")

    status, faces = svc._run_analyzer(analyzer, object())
    assert status == DETECTOR_INTERNAL_ERROR
    assert faces == []
    assert svc.counters["hq_detector_calls"] == 1
    assert svc.counters["hq_detector_errors"] == 1
    assert svc.counters.get("hq_detector_ok_empty", 0) == 0
    assert svc.counters.get("hq_detector_ok_faces", 0) == 0


def test_service_typed_outcome_ok_empty():
    svc = MainHistoryService(start_worker=False)
    status, faces = svc._run_analyzer(lambda img: detector_outcome(faces=[]),
                                      object())
    assert status == DETECTOR_OK_EMPTY
    assert faces == []
    assert svc.counters["hq_detector_ok_empty"] == 1
    assert svc.counters["hq_detector_errors"] == 0


def test_service_typed_outcome_error_status():
    svc = MainHistoryService(start_worker=False)
    status, faces = svc._run_analyzer(
        lambda img: detector_outcome(status=DETECTOR_INTERNAL_ERROR,
                                     error="x"), object())
    assert status == DETECTOR_INTERNAL_ERROR
    assert faces == []
    assert svc.counters["hq_detector_errors"] == 1


def test_service_none_analyzer_is_unavailable():
    svc = MainHistoryService(start_worker=False)
    status, faces = svc._run_analyzer(None, object())
    assert status == DETECTOR_UNAVAILABLE
    assert faces == []
    assert svc.counters["hq_detector_errors"] == 1
