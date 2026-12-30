"""V4.12 — resolutor paralelo: una sola ventana por cámara a la vez."""
import queue
import threading
import time
import types

from motor.core.hq_history import MainHistoryService


class _Fake:
    _resolver_loop = MainHistoryService._resolver_loop

    def __init__(self, max_decode=3, jobs=("a1", "a2", "b1", "b2")):
        self.cfg = types.SimpleNamespace(max_decode=max_decode)
        self._queue = queue.Queue()
        self._stop = threading.Event()
        self.counters = {"hq_fair_dispatches": 0}
        self._lock = threading.RLock()
        self._enqueued = set()
        self._inflight = set()
        self._extension_pending = {}
        self._tail_requeue = {}
        self._tail_first_seen = {}
        self._tail_attempts = {}
        self._terminal_requests = set()
        self.por_cam = {}
        self._global = 0
        self._global_max = 0
        self._glock = threading.Lock()
        for rid in jobs:
            self._queue.put((rid, None))

    def mono(self):
        return time.monotonic()

    def _job_camera(self, rid):
        return rid[0]

    def _pick_fair(self, pending, rotation):
        rid = next(iter(pending))
        return rid, pending.pop(rid)

    def _resolver_uno(self, rid, analyzer):
        cam = rid[0]
        with self._glock:
            self._global += 1
            self._global_max = max(self._global_max, self._global)
        st = self.por_cam.setdefault(cam, {"now": 0, "max": 0})
        st["now"] += 1
        st["max"] = max(st["max"], st["now"])
        time.sleep(0.15)
        st["now"] -= 1
        with self._glock:
            self._global -= 1

    def _liberar_ventana(self, cid, rid):
        pass

    def _note_motive(self, m):
        pass

    def _note_missing(self, *a):
        pass


def test_misma_camara_serializa_y_distintas_en_paralelo():
    f = _Fake(max_decode=3)
    t = threading.Thread(target=f._resolver_loop, daemon=True)
    t.start()
    deadline = time.time() + 5
    while len(f._terminal_requests) < 4 and time.time() < deadline:
        time.sleep(0.02)
    f._stop.set()
    t.join(timeout=2)
    assert len(f._terminal_requests) == 4
    # nunca dos ventanas de la misma cámara a la vez
    assert all(v["max"] == 1 for v in f.por_cam.values()), f.por_cam
    # cámaras distintas sí van en paralelo
    assert f._global_max >= 2, f"sin paralelismo entre cámaras ({f._global_max})"
