"""Catálogo y banco visual de /rf/lab: gates, intentos, aprobación manual y bloqueo global."""
import json
import os
import time
import urllib.error
import urllib.request

import pytest

from josvision_lab.labui.catalog import CARDS, GATES, cards_by_gate
from josvision_lab.labui.server import LabUiServer
from josvision_lab.labui.store import LabError, LabStore, default_state_path
from josvision_lab.realtime import RuntimeRegistry, make_physical_calibration


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read().decode("utf-8")


def _post(url, obj):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _post_error(url, obj):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(url, obj)
    return exc.value.code, json.loads(exc.value.read().decode("utf-8"))["error"]["code"]


def _store(tmp_path):
    return LabStore(default_state_path(str(tmp_path)), runtime=RuntimeRegistry())


def _accept_card(store, card_id, note="ok"):
    attempt = store.record_attempt(card_id, outcome="passed", notes="observado")
    return store.decide(card_id, decision="accepted", note=note, attempt_id=attempt["id"])


def _lat01_record(registry, revision="revL", **over):
    """Sesion de runtime AUTORITATIVA (servidor) para los flujos de gate.

    La aprobacion real de LAT-01 exige latencia fisica medida; aqui se simula
    un registro valido porque esta prueba solo verifica el avance de gates.
    """
    cam = {"source": "rf", "instance": "laboral", "id": "1", "name": "Pasillo"}
    profile = {"id": "GENERAL_REALTIME", "version": "general-realtime/1",
               "input_fps_min": 20.0, "perception_fps_min": 20.0,
               "max_p95_ms": 100.0, "max_p99_ms": 150.0, "max_age_ms": 300.0,
               "max_gap_ms": 250.0, "min_quality": 0.5, "certifies_realtime": True}
    record = {
        "scope": "rf", "camera": cam, "source_kind": "mjpeg_http", "source_real": True,
        "provider": {"name": "mediapipe-pose-server", "is_real": True},
        "profile": profile,
        "revision": revision,
        "metrics": {"samples": 40, "p50_ms": 45.0, "p95_ms": 80.0, "p99_ms": 110.0,
                    "input_fps": 30.0, "analyzed_fps": 28.0, "visual_fps": 28.0,
                    "quality": 0.8, "max_age_ms": 150.0, "max_gap_ms": 120.0,
                    "identity_mismatches": 0, "expired_used": 0, "profile_satisfied": True,
                    "duration_s": 30.0, "presented_frames": 60, "distributed_frames": 60},
        "diagnostics": {"confirmed": [], "suspected": []},
        "coverage_state": "OK", "timing_known": True,
        "duration_s": 30.0,
        "physical_latency": make_physical_calibration(
            camera={k: cam[k] for k in ("source", "instance", "id")}, profile=profile,
            revision=revision, p50_ms=40.0, p95_ms=75.0, p99_ms=90.0, samples=40,
            uncertainty_ms=5.0),
    }
    record.update(over)
    rec = registry.register(record)
    return rec, cam


def _accept_lat01(store, note="ok", revision="revL"):
    rec, cam = _lat01_record(store.runtime, revision=revision)
    attempt = store.record_attempt("LAT-01", outcome="passed", mode="camera", camera=cam,
                                   notes="evidencia de sesion de runtime",
                                   runtime_session_id=rec["session_id"])
    assert attempt["validation"]["eligible"], attempt["validation"]
    return store.decide("LAT-01", decision="accepted", note=note, attempt_id=attempt["id"])


def test_catalog_inventory_and_gate_order():
    assert len(CARDS) == 43
    assert len({c["id"] for c in CARDS}) == 43
    assert [g["id"] for g in GATES] == ["G0", "G1", "GL", *[f"G{i}" for i in range(2, 17)]]
    assert len(cards_by_gate("G1")) == 3
    assert len(cards_by_gate("GL")) == 1
    assert cards_by_gate("GL")[0]["id"] == "LAT-01"
    assert len(cards_by_gate("G6")) == 7
    assert len(cards_by_gate("G9")) == 8
    assert len(cards_by_gate("G15")) == 3
    assert {c["gate"] for c in CARDS} <= {g["id"] for g in GATES if not g.get("technical")}
    assert all(c["blocking"] for c in CARDS)


def test_labui_rejects_non_loopback_host():
    with pytest.raises(ValueError):
        LabUiServer(host="0.0.0.0", port=0)


def test_labui_page_is_visual_catalog_not_technical_runner(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        code, page = _get(srv.url)
        assert code == 200
        assert "JosVision · Catálogo de capacidades" in page
        assert "api('/api/status')" in page
        assert "Lista para probar" in page and "Superada" in page
        assert ".card.available" in page and ".card.accepted" in page
        assert ".card.unavailable" in page and "siguiente gate" in page
        assert "return 'unavailable next'" in page and "return 'unavailable'" in page
        assert 'src="http' not in page and 'href="http' not in page
        assert "/api/run" not in page and "Ejecutar todo" not in page

        code, raw = _get(srv.url + "/api/status")
        st = json.loads(raw)
        assert code == 200
        assert st["catalog_counts"] == {"cards": 43, "gates": 16}
        assert len(st["cards"]) == 43
        assert st["current_gate"] == "G1"
        assert st["global_blocked"] is False
        gate = {g["id"]: g for g in st["gates"]}
        assert gate["G0"]["status"] == "accepted" and gate["G0"]["technical"] is True
        assert gate["G1"]["status"] == "pending"
        assert gate["GL"]["status"] == "pending"
        assert gate["G2"]["status"] == "pending"
        g1_cards = [c for c in st["cards"] if c["gate"] == "G1"]
        assert {c["status"] for c in g1_cards} == {"planificada"}
        assert all(c["status"] == "bloqueada" for c in st["cards"] if c["gate"] in ("GL", "G2"))
        assert st["env"]["url"].endswith("/rf/lab")
        assert st["attempts"] == []
        assert {g["id"]: g for g in st["gates"]}["G1"]["checks"] == []
        assert not any(x in page for x in ("lab05-synthetic", "verify-lab00", "pytest"))
    finally:
        srv.stop()


def test_manual_gate_approval_and_global_block(tmp_path):
    st = _store(tmp_path)
    # Antes de habilitar G1 no se puede registrar un intento.
    with pytest.raises(LabError) as exc:
        st.record_attempt("PER-01", outcome="passed")
    assert exc.value.code == "GATE_NOT_READY"

    ready = st.gate_ready("G1", revision="rev1", checks=["pytest", "verify_lab00"])
    with pytest.raises(LabError) as exc:
        st.gate_ready("G1", revision="rev1")
    assert exc.value.code == "GATE_ALREADY_READY"
    snap = st.status({})
    assert snap["current_gate"] == "G1"
    assert {c["id"]: c["status"] for c in snap["cards"]
            if c["gate"] == "G1"} == {"PER-01": "lista_para_probar",
                                      "PER-02": "lista_para_probar",
                                      "PER-03": "lista_para_probar"}
    assert ready["ready_id"].startswith("rdy-")

    # Un intento pasa a revisión, pero no aprueba la tarjeta.
    a1 = st.record_attempt("PER-01", outcome="passed", notes="lo he visto")
    snap = st.status({})
    card = next(c for c in snap["cards"] if c["id"] == "PER-01")
    assert card["status"] == "en_revision"
    # La decisión no puede ejercerse desde una tarjeta bloqueada.
    with pytest.raises(LabError) as exc:
        st.record_attempt("PER-04", outcome="passed")
    assert exc.value.code == "CARD_BLOCKED"

    st.decide("PER-01", decision="accepted", note="ok", attempt_id=a1["id"])
    snap = st.status({})
    gate = {g["id"]: g for g in snap["gates"]}["G1"]
    assert gate["status"] == "waiting_approval"
    assert snap["current_gate"] == "G1"

    _accept_card(st, "PER-02")
    _accept_card(st, "PER-03")
    snap = st.status({})
    assert snap["current_gate"] == "GL"
    assert {g["id"]: g for g in snap["gates"]}["G1"]["status"] == "accepted"
    assert all(c["status"] == "planificada" for c in snap["cards"] if c["gate"] == "GL")
    assert all(c["status"] == "bloqueada" for c in snap["cards"] if c["gate"] == "G2")

    # GL (latencia base) es obligatorio antes de brazos y gestos.
    st.gate_ready("GL", revision="revL", checks=["pytest"])
    _accept_lat01(st)
    snap = st.status({})
    assert snap["current_gate"] == "G2"
    assert {g["id"]: g for g in snap["gates"]}["GL"]["status"] == "accepted"
    assert all(c["status"] == "planificada" for c in snap["cards"] if c["gate"] == "G2")

    # G2: un rechazo detiene globalmente incluso lo que vendría después.
    st.gate_ready("G2", revision="rev2", checks=["pytest"])
    a = st.record_attempt("PER-04", outcome="failed", notes="no levantó el brazo")
    st.decide("PER-04", decision="rejected", note="no cumple", attempt_id=a["id"])
    snap = st.status({})
    assert snap["global_blocked"] is True and snap["failure"]["card_id"] == "PER-04"
    assert {g["id"]: g for g in snap["gates"]}["G2"]["status"] == "failed"
    with pytest.raises(LabError) as exc:
        st.record_attempt("PER-05", outcome="passed")
    assert exc.value.code == "DEVELOPMENT_BLOCKED"
    with pytest.raises(LabError) as exc:
        st.gate_ready("G3", revision="rev3")
    assert exc.value.code == "GATE_NOT_CURRENT"
    with pytest.raises(LabError) as exc:
        st.gate_ready("G2", revision="rev2")
    assert exc.value.code == "REVISION_UNCHANGED"

    # Corregir y volver a preparar el gate con una revisión nueva reabre la prueba.
    old_ready = {g["id"]: g for g in st.status({})["gates"]}["G2"]["ready_id"]
    ready2 = st.gate_ready("G2", revision="rev2b", checks=["pytest"])
    snap = st.status({})
    assert snap["global_blocked"] is False and snap["current_gate"] == "G2"
    assert {c["id"]: c["status"] for c in snap["cards"]
            if c["gate"] == "G2"} == {"PER-04": "lista_para_probar",
                                      "PER-05": "lista_para_probar"}
    assert ready2["ready_id"] != old_ready

    # El intento antiguo no es válido para la revisión nueva.
    with pytest.raises(LabError) as exc:
        st.decide("PER-04", decision="accepted", note="viejo", attempt_id=a["id"])
    assert exc.value.code == "ATTEMPT_REQUIRED"


def test_invalidation_reopens_gate_and_keeps_history(tmp_path):
    st = _store(tmp_path)
    st.gate_ready("G1", revision="rev1", checks=["pytest"])
    for card_id in ("PER-01", "PER-02", "PER-03"):
        _accept_card(st, card_id)
    assert st.status({})["current_gate"] == "GL"
    st.gate_ready("GL", revision="revL", checks=["pytest"])
    _accept_lat01(st)
    assert st.status({})["current_gate"] == "G2"

    st.invalidate_card("PER-02", reason="cambió el detector de postura")
    snap = st.status({})
    card = next(c for c in snap["cards"] if c["id"] == "PER-02")
    assert card["status"] == "obsoleta"
    assert snap["current_gate"] == "G1"
    assert {g["id"]: g for g in snap["gates"]}["G1"]["status"] == "waiting_approval"
    assert len(st.status({})["decisions"]) == 4

    # Hay que repetir el intento y volver a aprobar manualmente.
    _accept_card(st, "PER-02", note="repetida tras cambio")
    assert st.status({})["current_gate"] == "G2"

    # La persistencia sobrevive a una nueva instancia.
    st2 = LabStore(default_state_path(str(tmp_path)))
    assert st2.status({})["current_gate"] == "G2"
    assert os.path.isfile(default_state_path(str(tmp_path)))


def test_labui_serves_pose_bench_assets_only_from_whitelist(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        _, page = _get(srv.url)
        assert "/rf/lab/assets/bench.js" in page
        assert "Esqueleto sintético" in page
        # COR-04: la UI consume el runtime del servidor por WebSocket JVR1 y NO
        # ejecuta MediaPipe en el navegador para las tarjetas de camara.
        assert "JVR1" in page and "new WebSocket" in page
        assert "PoseLandmarker" not in page and "detectForVideo" not in page
        assert "src=\"http" not in page

        code, bench = _get(srv.url + "/assets/bench.js")
        assert code == 200 and "classifyScene" in bench

        with urllib.request.urlopen(srv.url + "/assets/pose/manifest.json", timeout=10) as r:
            assert r.status == 200
            assert "application/json" in r.headers["Content-Type"]
            manifest = json.loads(r.read().decode("utf-8"))
        assert manifest["schema"] == "josvision.labui-assets/1"
        assert manifest["library"]["version"] == "1.5.0"

        # Solo los nombres de la lista cerrada; nada de rutas arbitrarias.
        for bad in ("/assets/pose/no-existe", "/assets/pose/..%2F..%2Fserver.py",
                    "/assets/pose/..%2Fui.py", "/assets/pose/"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(srv.url + bad, timeout=10)
            assert exc.value.code == 404

        _, raw = _get(srv.url + "/api/status")
        pose = json.loads(raw)["env"]["pose"]
        assert pose["client"] is True and pose["assets_ready"] is True
        assert pose["in_browser"] is True
    finally:
        srv.stop()


def test_attempt_camera_reference_is_required_and_sanitized(tmp_path):
    st = _store(tmp_path)
    st.gate_ready("G1", revision="rev-cam", checks=["pytest"])
    with pytest.raises(LabError) as exc:
        st.record_attempt("PER-01", outcome="passed", mode="camera")
    assert exc.value.code == "CAMERA_REQUIRED"
    with pytest.raises(LabError) as exc:
        st.record_attempt("PER-01", outcome="passed", mode="camera",
                          camera={"source": "rf", "id": "", "name": "Sin id"})
    assert exc.value.code == "CAMERA_INVALID"
    attempt = st.record_attempt(
        "PER-01", outcome="passed", mode="camera",
        camera={"source": "ojos", "instance": "ojos", "id": "4", "name": "Oficina",
                "live_url": "/ojos/live?id=4&token=no-debe-guardarse"},
    )
    assert attempt["camera"] == {"source": "ojos", "instance": "ojos",
                                 "id": "4", "name": "Oficina"}
    synth = st.record_attempt("PER-01", outcome="passed", mode="synthetic")
    assert synth["camera"] is None


def test_external_state_change_is_seen_by_long_lived_store(tmp_path):
    path = default_state_path(str(tmp_path))
    server_side = LabStore(path)      # como el servidor: abierto antes del cambio
    cli_side = LabStore(path)         # como `labui-state ready --gate G1`
    cli_side.gate_ready("G1", revision="rev1", checks=["pytest"])
    snap = server_side.status({})
    assert snap["current_gate"] == "G1"
    assert {c["id"]: c["status"] for c in snap["cards"]
            if c["gate"] == "G1"}["PER-01"] == "lista_para_probar"
    # El servidor registra un intento sin pisar lo que escribió el CLI.
    server_side.record_attempt("PER-01", outcome="passed")
    fresh = LabStore(path).status({})
    assert fresh["current_gate"] == "G1"
    assert any(a["card_id"] == "PER-01" for a in fresh["attempts"])


def test_http_api_ready_attempt_decision_and_errors(tmp_path):
    srv = LabUiServer(port=0, out_root=str(tmp_path), repo_root=None)
    srv.start()
    try:
        code, resp = _post(srv.url + "/api/gates/G1/ready",
                           {"revision": "abc123", "checks": ["pytest -q", "verify_lab00.py PASS"]})
        assert code == 200 and resp["ok"] and resp["ready"]["gate_id"] == "G1"
        _, raw = _get(srv.url + "/api/status")
        st = json.loads(raw)
        assert st["current_gate"] == "G1"
        assert {c["id"]: c["status"] for c in st["cards"] if c["gate"] == "G1"}["PER-01"] == "lista_para_probar"

        code, resp = _post(srv.url + "/api/cards/PER-01/attempts",
                           {"outcome": "passed", "notes": "visto en cámara", "mode": "camera",
                            "camera": {"source": "rf", "instance": "laboral",
                                       "id": "12", "name": "Pasillo"}})
        assert code == 200 and resp["attempt"]["card_id"] == "PER-01"
        assert resp["attempt"]["camera"]["id"] == "12"
        code, resp = _post(srv.url + "/api/cards/PER-01/decision",
                           {"decision": "accepted", "note": "confirmado"})
        assert code == 200 and resp["decision"]["decision"] == "accepted"
        _, raw = _get(srv.url + "/api/cards/PER-01")
        assert json.loads(raw)["status"] == "superada"

        # Gate posterior no preparado y decisión sin intento -> error JSON estable.
        code, err = _post_error(srv.url + "/api/gates/G2/ready", {"revision": "abc"})
        assert code == 409 and err == "GATE_NOT_CURRENT"
        code, err = _post_error(srv.url + "/api/cards/PER-02/decision", {"decision": "accepted"})
        assert code == 409 and err == "ATTEMPT_REQUIRED"
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post(srv.url + "/api/cards/NO-EXISTE/attempts", {"outcome": "passed"})
        assert exc.value.code == 404
    finally:
        srv.stop()
