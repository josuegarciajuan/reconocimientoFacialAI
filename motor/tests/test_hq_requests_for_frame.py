"""V4.12 — una petición terminada no hace ambigua a otra viva."""
import types

from motor.core.hq_history import MainHistoryService, PassRequest


def _req(rid, cam="50", a=100.0, b=104.0):
    return PassRequest(
        request_id=rid, local_id=1, camera_id=cam, event_id="e",
        track_id=rid, session_key=f"1:{cam}:{rid}", first_ts=a, last_ts=b,
        samples=(), frame_idx=1, frame_sha256="x", frame_bytes=10,
        ref_size=(64, 48), roi_norm=(0.2, 0.2, 0.6, 0.6))


class _Fake:
    cfg = types.SimpleNamespace(clock_tol_s=0.9)
    _requests_for_frame = MainHistoryService._requests_for_frame

    def __init__(self, reqs, terminal):
        import threading
        self._lock = threading.RLock()
        self._requests = {r.request_id: r for r in reqs}
        self._terminal_requests = set(terminal)


def test_terminal_no_bloquea():
    a, b = _req("a"), _req("b")
    f = _Fake([a, b], {"b"})
    out = f._requests_for_frame(a, 102.0)
    assert [r.request_id for r in out] == ["a"]


def test_viva_si_compite():
    a, b = _req("a"), _req("b")
    f = _Fake([a, b], set())
    out = f._requests_for_frame(a, 102.0)
    assert sorted(r.request_id for r in out) == ["a", "b"]
