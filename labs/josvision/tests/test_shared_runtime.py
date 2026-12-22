"""Runtime compartido y leases independientes con LabUI como cliente del servicio.

Estas pruebas sustituyen el antiguo ``RuntimeService`` embebido: ahora LabUI es
SOLO cliente loopback del servicio autonomo ``rf-josvision-runtime``. El servicio
real (SessionManager + TransportServer) se levanta in-process en un puerto
efimero; no se depende de systemd ni de la red externa.
"""
import time

from josvision_lab.realtime import RuntimeRegistry, RuntimeService
from runtime_harness import ServiceHarness, lifetime_body


def _service(harness, **kw):
    return RuntimeService(RuntimeRegistry(), enabled=True, revision="rev",
                          runtime_url=harness.url, **kw)


def _synthetic(**over):
    body = {"camera": {"source": "lab", "instance": "lab", "id": "7", "name": "Cam"},
            "source": {"kind": "synthetic", "fps": 30, "diagnostic": True},
            "profile_id": "DIAGNOSTIC", "provider_kind": "simulated"}
    body.update(over)
    return body


def test_sequential_leases_share_one_runtime_but_are_distinct():
    h = ServiceHarness(lease_grace_s=0)
    try:
        svc = _service(h)
        a = svc.start_session(**_synthetic())
        b = svc.start_session(**_synthetic())
        # Cada adquisicion devuelve una lease distinta...
        assert a["lease_id"] != b["lease_id"]
        assert a["session_id"] != b["session_id"]
        # ...pero comparten el MISMO runtime/engine/canal.
        assert a["runtime_id"] == b["runtime_id"]
        assert a["transport"]["channel"] == b["transport"]["channel"]
        # El puerto interno del transporte nunca se expone al navegador.
        assert "port" not in a["transport"] and "token" not in a
        status = h.call("GET", "/status")[1]
        assert len(status["runtimes"]) == 1
        assert len(status["leases"]) == 2
        # El ticket se puede renovar sin crear otro runtime.
        t = svc.renew_ticket(a["session_id"])
        assert t and t["ticket"] and t["channel"] == a["transport"]["channel"]
        assert len(h.call("GET", "/status")[1]["runtimes"]) == 1
    finally:
        h.stop()


def test_different_profile_or_camera_gets_distinct_runtime():
    h = ServiceHarness(lease_grace_s=0)
    try:
        svc = _service(h)
        a = svc.start_session(**_synthetic())
        b = svc.start_session(**_synthetic(profile_id="GENERAL_REALTIME"))
        c = svc.start_session(**_synthetic(
            camera={"source": "lab", "instance": "lab", "id": "8", "name": "Otra"}))
        assert len({a["runtime_id"], b["runtime_id"], c["runtime_id"]}) == 3
        assert len({a["lease_id"], b["lease_id"], c["lease_id"]}) == 3
        assert len(h.call("GET", "/status")[1]["runtimes"]) == 3
    finally:
        h.stop()


def test_two_consumers_independent_leases_close_isolation():
    h = ServiceHarness(lease_grace_s=0)
    try:
        consumer_a = _service(h)
        consumer_b = _service(h)
        a = consumer_a.start_session(**_synthetic())
        b = consumer_b.start_session(**_synthetic())
        assert a["runtime_id"] == b["runtime_id"]
        assert a["lease_id"] != b["lease_id"]
        # Cerrar A no interrumpe a B ni destruye el runtime compartido.
        assert consumer_a.stop_session(a["session_id"]) is True
        assert consumer_b.heartbeat(b["session_id"]) is not None
        assert consumer_b.snapshot(b["session_id"]) is not None
        assert len(h.call("GET", "/status")[1]["runtimes"]) == 1
        # Cerrar B (ultima lease) cierra el runtime.
        assert consumer_b.stop_session(b["session_id"]) is True
        status = h.call("GET", "/status")[1]
        assert status["leases"] == [] and status["runtimes"] == []
    finally:
        h.stop()


def test_expiry_of_one_lease_does_not_affect_other():
    class FakeClock:
        def __init__(self):
            self.t = 1000.0

        def __call__(self):
            return self.t

        def advance(self, dt):
            self.t += float(dt)

    clock = FakeClock()
    h = ServiceHarness(lease_ttl_s=6.0, lease_grace_s=0.0, clock_s=clock)
    try:
        svc = _service(h)
        a = svc.start_session(**_synthetic())
        b = svc.start_session(**_synthetic())
        clock.advance(4.0)
        assert svc.heartbeat(a["session_id"]) is not None  # A renovada hasta t+10
        clock.advance(3.0)  # t+7: B expira
        h.manager._leases.sweep()
        assert svc.heartbeat(a["session_id"]) is not None
        assert svc.heartbeat(b["session_id"]) is None  # B expirada
        assert len(h.call("GET", "/status")[1]["runtimes"]) == 1
        clock.advance(10.0)
        h.manager._leases.sweep()
        assert h.call("GET", "/status")[1]["runtimes"] == []
    finally:
        h.stop()


def test_stop_all_only_releases_own_leases():
    h = ServiceHarness(lease_grace_s=0)
    try:
        consumer_a = _service(h)
        consumer_b = _service(h)
        a = consumer_a.start_session(**_synthetic())
        b = consumer_b.start_session(**_synthetic())
        consumer_a.stop_all()
        # A libero solo su lease; B sigue viva en el mismo runtime.
        assert consumer_b.heartbeat(b["session_id"]) is not None
        status = h.call("GET", "/status")[1]
        assert [l["lease_id"] for l in status["leases"]] == [b["lease_id"]]
        assert len(status["runtimes"]) == 1
    finally:
        h.stop()


def test_snapshot_registers_ineligible_synthetic_evidence():
    h = ServiceHarness(lease_grace_s=0)
    try:
        svc = _service(h)
        a = svc.start_session(**_synthetic())
        time.sleep(0.5)
        snap = svc.snapshot(a["session_id"])
        assert snap is not None
        assert snap["source_real"] is False
        assert snap["runtime_id"] == a["runtime_id"]
        assert snap["session_id"] == a["lease_id"]
        assert "metrics" in snap and "snapshot" in snap
    finally:
        h.stop()


def test_labui_realtime_module_does_not_instantiate_engine():
    """LabUI no debe importar ni instanciar motor, fuentes, transporte ni MediaPipe."""
    import ast
    import inspect
    from josvision_lab import realtime as rt_mod
    tree = ast.parse(inspect.getsource(rt_mod))
    forbidden_modules = ("josvision_runtime.camera_runtime", "josvision_runtime.transport",
                         "josvision_runtime.sources", "josvision_runtime.inference",
                         "josvision_runtime.engine")
    forbidden_names = ("CameraRuntime", "CameraRuntimePool", "TransportServer",
                       "MediaPipePoseProvider", "RealtimeEngine", "open_source")
    imported = set()
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            for a in node.names:
                imported.add(a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                imported.add(a.name)
        elif isinstance(node, ast.Name):
            used.add(node.id)
    for mod in forbidden_modules:
        assert mod not in imported, f"LabUI realtime importa {mod}"
    for name in forbidden_names:
        assert name not in imported, f"LabUI realtime importa {name}"
        assert name not in used, f"LabUI realtime usa {name}"
    # Tampoco mantiene atributos de motor embebido en el cliente.
    svc = rt_mod.RuntimeService(rt_mod.RuntimeRegistry(), enabled=False)
    for attr in ("_pool", "_transport", "_engines", "transport_port"):
        assert not hasattr(svc, attr), f"RuntimeService aun expone {attr}"
