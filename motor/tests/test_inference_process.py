"""Tests del proceso de inferencia aislado (V4.3/T03).

Cubren: equivalencia (proceso vs en-hilo), caída del hijo, timeout, cola
llena, apagado ordenado, 42 cámaras simuladas y reembed. Los tests de modelo
real se ejecutan solo si los modelos buffalo_l están presentes.
"""
from __future__ import annotations

import os
import threading
import time

import numpy as np
import pytest

from motor.core.inference_process import DetectorError, InferenceProcessClient


def _img(seed: int = 0, h: int = 60, w: int = 80):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, size=(h, w, 3), dtype=np.uint8)


def _client(**kw):
    kw.setdefault("stub", True)
    kw.setdefault("lanes_per_process", 2)
    kw.setdefault("processes", 1)
    kw.setdefault("timeout_s", 15.0)
    kw.setdefault("queue_timeout_s", 15.0)
    kw.setdefault("nice", 0)
    kw.setdefault("shm_mb", 1)
    return InferenceProcessClient(**kw)


def _wait_alive(client, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        snap = client.snapshot()
        if any(ch["alive"] for ch in snap["children"]):
            return True
        time.sleep(0.1)
    return False


def test_analyze_stub_equivalence_and_shapes():
    from motor.core.inference_process import _stub_analyze

    c = _client()
    try:
        img = _img(3)
        faces = c.analyze(img, det_size=640, min_score=0.5)
        expected = _stub_analyze(img, 640, 0.5)
        assert len(faces) == len(expected)
        for a, b in zip(faces, expected):
            assert a.bbox == b.bbox
            assert abs(a.det_score - b.det_score) < 1e-6
            assert np.allclose(a.embedding, b.embedding)
            assert a.embedding.dtype == np.float32
        # reembed
        kps = np.zeros((5, 2), dtype=np.float32)
        emb = c.reembed(img, kps)
        assert emb is not None and emb.shape == (512,)
        assert abs(float(np.linalg.norm(emb)) - 1.0) < 1e-4
        snap = c.snapshot()
        assert snap["enabled"] and snap["ok"] >= 2 and snap["errors"] == 0
        assert snap["children"][0]["alive"] is True
        assert snap["children"][0]["pid"]
    finally:
        c.stop()


def test_child_crash_returns_terminal_error_and_restarts():
    c = _client(stub_die_on=777, lanes_per_process=1)
    try:
        with pytest.raises(DetectorError):
            c.analyze(_img(1), det_size=777, min_score=0.5)
        assert c.snapshot()["errors"] >= 1
        assert _wait_alive(c, 10.0)
        # Tras el reinicio supervisado el cliente vuelve a servir trabajos.
        end = time.time() + 15.0
        ok = False
        while time.time() < end:
            try:
                faces = c.analyze(_img(2), det_size=640, min_score=0.5)
                assert isinstance(faces, list)
                ok = True
                break
            except DetectorError:
                time.sleep(0.2)
        assert ok, "el cliente no se recuperó tras la caída del hijo"
        assert c.snapshot()["restarts"] >= 1
    finally:
        c.stop()


def test_timeout_kills_lane_process_and_recovers():
    c = _client(stub_sleep=2.0, lanes_per_process=1, timeout_s=0.3)
    try:
        # Espera a que el hijo esté listo (preload + hello) antes de medir.
        end = time.time() + 15.0
        while time.time() < end:
            try:
                c.ping(timeout_s=2.0)
                break
            except DetectorError:
                time.sleep(0.1)
        t0 = time.time()
        with pytest.raises(DetectorError):
            c.analyze(_img(4), det_size=640, min_score=0.5)
        assert time.time() - t0 < 2.0
        snap = c.snapshot()
        assert snap["timeouts"] >= 1
        # El supervisor reinicia; con el stub lento no esperamos éxito rápido,
        # solo que el proceso vuelva a estar vivo.
        assert _wait_alive(c, 10.0)
    finally:
        c.stop()


def test_queue_full_bounded():
    c = _client(stub_sleep=1.0, lanes_per_process=1, queue_timeout_s=5.0,
                max_pending=1, timeout_s=8.0)
    try:
        results = []

        def work():
            try:
                c.analyze(_img(5), det_size=640, min_score=0.5)
                results.append("ok")
            except DetectorError as exc:
                results.append(str(exc))

        t1 = threading.Thread(target=work)
        t1.start()
        time.sleep(0.2)  # ocupa el único lane y bloquea en cola
        t2 = threading.Thread(target=work)
        t2.start()
        time.sleep(0.2)  # primer esperando en cola
        with pytest.raises(DetectorError):
            c.analyze(_img(6), det_size=640, min_score=0.5)
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert c.snapshot()["queue_full"] >= 1
    finally:
        c.stop()


def test_shutdown_leaves_no_children():
    c = _client()
    faces = c.analyze(_img(7), det_size=640, min_score=0.5)
    assert isinstance(faces, list)
    pids = [ch["pid"] for ch in c.snapshot()["children"] if ch["pid"]]
    assert pids
    c.stop()
    for pid in pids:
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"hijo huérfano vivo tras stop: {pid}")
    snap = c.snapshot()
    assert all(not ch["alive"] for ch in snap["children"])


def test_42_cameras_simulated_no_errors():
    c = _client(lanes_per_process=3, processes=1, max_pending=64,
                queue_timeout_s=30.0)
    try:
        errors = []
        lock = threading.Lock()

        def cam(i):
            try:
                for k in range(3):
                    faces = c.analyze(_img(i * 10 + k), det_size=640,
                                      min_score=0.5)
                    if not isinstance(faces, list):
                        raise AssertionError("respuesta inválida")
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(f"cam{i}: {exc!r}")

        threads = [threading.Thread(target=cam, args=(i,)) for i in range(42)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors[:3]
        snap = c.snapshot()
        assert snap["ok"] == 42 * 3
        assert snap["errors"] == 0
    finally:
        c.stop()


def _models_available() -> bool:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in (os.path.join(root, "motor", "models", "buffalo_l"),
                 os.path.join(os.path.expanduser("~"), ".insightface", "models", "buffalo_l")):
        if os.path.isdir(cand):
            return True
    return False


@pytest.mark.skipif(not _models_available(), reason="modelos buffalo_l ausentes")
def test_real_model_equivalence_process_vs_inthread():
    from motor.core.model import analyze

    c = _client(stub=False, lanes_per_process=1, timeout_s=120.0)
    try:
        img = _img(11, h=240, w=320)
        f_proc = c.analyze(img, det_size=640, min_score=0.3)
        f_loc = analyze(img, det_size=(640, 640), min_score=0.3)
        assert len(f_proc) == len(f_loc)
        for a, b in zip(f_proc, f_loc):
            assert abs(a.bbox[0] - b.bbox[0]) <= 1
            assert abs(a.bbox[1] - b.bbox[1]) <= 1
            assert abs(a.bbox[2] - b.bbox[2]) <= 1
            assert abs(a.bbox[3] - b.bbox[3]) <= 1
            cos = float(np.dot(a.embedding, b.embedding) /
                        (np.linalg.norm(a.embedding) * np.linalg.norm(b.embedding)))
            assert cos >= 0.999
    finally:
        c.stop()
