"""V4.12 — el resolutor histórico atiende varias peticiones a la vez."""
import queue
import threading
import time
import types

from motor.core.hq_history import MainHistoryService as HistoryService


class _Fake:
    def __init__(self, max_decode=3, n=6):
        self.cfg = types.SimpleNamespace(max_decode=max_decode)
        self._queue = queue.Queue()
        self._stop = threading.Event()
        self.counters = {"hq_fair_dispatches": 0}
        self._lock = threading.RLock()
        self._enqueued = set()
        self._extension_pending = {}
        self._tail_requeue = {}
        self._tail_first_seen = {}
        self._tail_attempts = {}
        self._terminal_requests = set()
        self._inflight = set()
        self.motivos = []
        self.liberadas = []
        self._concurrent = 0
        self._max = 0
        self.monotonic = time.monotonic
        for i in range(n):
            self._queue.put((f"r{i}", None))

    # método real bajo prueba
    _resolver_loop = HistoryService._resolver_loop

    def mono(self):
        return time.monotonic()

    def _job_camera(self, rid):
        return rid   # una cámara por petición (mide paralelismo entre cámaras)

    def _pick_fair(self, pending, rotation):
        rid = next(iter(pending))
        return rid, pending.pop(rid)

    def _resolver_uno(self, rid, analyzer):
        self._concurrent += 1
        self._max = max(self._max, self._concurrent)
        time.sleep(0.15)
        self._concurrent -= 1

    def _liberar_ventana(self, cid, rid):
        self.liberadas.append(rid)

    def _note_motive(self, m):
        self.motivos.append(m)

    def _note_missing(self, *a):
        pass


def test_resuelve_en_paralelo():
    f = _Fake(max_decode=3, n=6)
    t = threading.Thread(target=f._resolver_loop, daemon=True)
    t.start()
    deadline = time.time() + 5
    while len(f._terminal_requests) < 6 and time.time() < deadline:
        time.sleep(0.02)
    f._stop.set()
    t.join(timeout=2)
    assert len(f._terminal_requests) == 6
    assert f._max >= 2, f"no hubo paralelismo (max {f._max})"
    assert f._max <= 3
    assert sorted(f.liberadas) == [f"r{i}" for i in range(6)] or len(
        f.liberadas) == 6
