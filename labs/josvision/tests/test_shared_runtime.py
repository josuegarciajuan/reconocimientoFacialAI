"""Runtime compartido por camara en el servicio de laboratorio (LAT-01)."""
import time

from josvision_lab.realtime import RuntimeRegistry, RuntimeService
from josvision_runtime.cameras import CameraResolver


def _service(**kw):
    return RuntimeService(RuntimeRegistry(), enabled=True, revision="rev",
                          resolver=CameraResolver({}), **kw)


def _synthetic(**over):
    body = {"camera": {"source": "lab", "instance": "lab", "id": "7", "name": "Cam"},
            "source": {"kind": "synthetic", "fps": 30, "diagnostic": True},
            "profile_id": "DIAGNOSTIC", "provider_kind": "simulated"}
    body.update(over)
    return body


def test_same_camera_profile_provider_shares_one_runtime():
    svc = _service(consumers_ttl_s=0, startup_ttl_s=0)
    try:
        a = svc.start_session(**_synthetic())
        b = svc.start_session(**_synthetic())
        assert a["session_id"] == b["session_id"]
        assert a["transport"]["channel"] == b["transport"]["channel"]
        assert len(svc._pool.all()) == 1
        assert len([s for s in svc.status()["sessions"] if not s["closed"]]) == 1
        # el ticket se puede renovar para reconexiones sin crear otra sesion
        t = svc.renew_ticket(a["session_id"])
        assert t and t["ticket"] and t["channel"] == a["transport"]["channel"]
    finally:
        svc.stop_all()


def test_different_profile_or_camera_gets_distinct_runtime():
    svc = _service(consumers_ttl_s=0, startup_ttl_s=0)
    try:
        a = svc.start_session(**_synthetic())
        b = svc.start_session(**_synthetic(profile_id="GENERAL_REALTIME"))
        c = svc.start_session(**_synthetic(
            camera={"source": "lab", "instance": "lab", "id": "8", "name": "Otra"}))
        assert len({a["session_id"], b["session_id"], c["session_id"]}) == 3
        assert len(svc._pool.all()) == 3
    finally:
        svc.stop_all()


def test_idle_session_without_consumers_is_reaped_and_declared_closed():
    svc = _service(consumers_ttl_s=0.2, startup_ttl_s=0.2)
    try:
        a = svc.start_session(**_synthetic())
        sid = a["session_id"]
        time.sleep(0.35)
        reaped = svc._pool.sweep()
        assert [r.session_id for r in reaped] == [sid]
        assert svc._engines[sid]["closed"] is True
        assert svc.renew_ticket(sid) is None
        # pedir de nuevo la camara tras recolectar crea una sesion nueva y sana
        b = svc.start_session(**_synthetic())
        assert b["session_id"] != sid
        assert len(svc._pool.all()) == 1
    finally:
        svc.stop_all()
