"""COR-08: renovacion tecnica auditada del gate GL (T-COR08-11..T-COR08-16).

* Conserva historial y aprobaciones G1.
* No fabrica rechazo ni decision humana.
* Mantiene G2 bloqueado y LAT-01 no aprobada automaticamente.
* Una sesion de la revision obsoleta NO puede aprobar LAT-01 tras renovar.
"""
import json
import os
import subprocess
import sys

import pytest

LAB = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(LAB, "..", ".."))
RUNTIME_SRC = os.path.join(REPO, "packages", "josvision-runtime", "src")
if os.path.isdir(RUNTIME_SRC) and RUNTIME_SRC not in sys.path:
    sys.path.insert(0, RUNTIME_SRC)

from josvision_lab.labui.store import LabError, LabStore, default_state_path  # noqa: E402
from josvision_lab.realtime import RuntimeRegistry  # noqa: E402


def _store(tmp_path):
    return LabStore(default_state_path(str(tmp_path)), runtime=RuntimeRegistry())


def _to_gl_ready(store, rev="revA"):
    store.gate_ready("G1", revision="rev1", checks=["pytest"])
    for cid in ("PER-01", "PER-02", "PER-03"):
        a = store.record_attempt(cid, outcome="passed", notes="ok")
        store.decide(cid, decision="accepted", note="ok", attempt_id=a["id"])
    store.gate_ready("GL", revision=rev, checks=["pytest runtime 95"])


def _renew(store, rev="revB", fp="fp-new", **over):
    kw = dict(revision=rev, checks=["pytest runtime 95", "pytest lab 217"],
              fingerprint=fp, reason="revision tecnica vigente COR-01..COR-08",
              components={"runtime_fingerprint": "rt-fp", "model_sha256": "abc"})
    kw.update(over)
    return store.renew_gate_ready("GL", **kw)


def test_renewal_preserves_history_and_g1_approvals(tmp_path):
    st = _store(tmp_path)
    _to_gl_ready(st, rev="revA")
    before = st.status({})
    old_ready = next(g for g in before["gates"] if g["id"] == "GL")
    accepted_before = [d["card_id"] for d in before["decisions"] if d["decision"] == "accepted"]
    assert set(accepted_before) == {"PER-01", "PER-02", "PER-03"}

    ready = _renew(st)
    assert ready["revision"] == "revB" and ready["fingerprint"] == "fp-new"
    assert ready["renewed_from"] == old_ready["ready_id"]
    assert len(ready["history"]) == 1
    assert ready["history"][0]["revision"] == "revA"
    assert ready["history"][0]["ready_id"] == old_ready["ready_id"]

    snap = st.status({})
    gates = {g["id"]: g for g in snap["gates"]}
    # G1 conservado, GL listo (no fallido), G2 sigue bloqueado
    assert gates["G1"]["status"] == "accepted"
    assert gates["GL"]["status"] == "ready"
    assert snap["current_gate"] == "GL"
    assert snap["global_blocked"] is False
    assert all(c["status"] == "bloqueada" for c in snap["cards"] if c["gate"] == "G2")
    # LAT-01 no aprobada automaticamente
    lat = next(c for c in snap["cards"] if c["id"] == "LAT-01")
    assert lat["status"] == "lista_para_probar"
    assert gates["GL"]["revision"] == "revB"
    # las decisiones humanas de G1 siguen en el historial; no hay decisiones nuevas
    accepted_after = [d["card_id"] for d in snap["decisions"] if d["decision"] == "accepted"]
    assert set(accepted_after) == {"PER-01", "PER-02", "PER-03"}
    assert st._state["gate_renewals"][0]["previous_revision"] == "revA"


def test_renewal_rejects_wrong_states_and_missing_audit_fields(tmp_path):
    st = _store(tmp_path)
    _to_gl_ready(st)
    with pytest.raises(LabError) as e1:
        _renew(st, fp="")
    assert e1.value.code == "FINGERPRINT_REQUIRED"
    with pytest.raises(LabError) as e2:
        _renew(st, checks=[])
    assert e2.value.code == "CHECKS_REQUIRED"
    with pytest.raises(LabError) as e3:
        _renew(st, reason="")
    assert e3.value.code == "REASON_REQUIRED"
    # misma revision + fingerprint -> no-op rechazado
    first = _renew(st)
    with pytest.raises(LabError) as e4:
        _renew(st, rev=first["revision"], fp=first["fingerprint"])
    assert e4.value.code == "RENEWAL_UNCHANGED"
    # gate ya superado (G1) no se renueva
    with pytest.raises(LabError) as e5:
        st.renew_gate_ready("G1", revision="revX", checks=["c"], fingerprint="f", reason="r")
    assert e5.value.code == "GATE_ACCEPTED"
    # gate no actual
    with pytest.raises(LabError) as e6:
        st.renew_gate_ready("G2", revision="revX", checks=["c"], fingerprint="f", reason="r")
    assert e6.value.code == "GATE_NOT_CURRENT"


def test_renewal_not_allowed_after_failure(tmp_path):
    st = _store(tmp_path)
    _to_gl_ready(st)
    a = st.record_attempt("LAT-01", outcome="failed", mode="camera",
                          camera={"source": "rf", "instance": "laboral", "id": "1", "name": "P"},
                          notes="no cumple")
    st.decide("LAT-01", decision="rejected", note="no", attempt_id=a["id"])
    with pytest.raises(LabError) as e:
        _renew(st)
    assert e.value.code == "GATE_FAILED"


def test_old_revision_attempt_does_not_count_after_renewal(tmp_path):
    st = _store(tmp_path)
    _to_gl_ready(st, rev="revA")
    # intento registrado en la preparacion vieja (revA) queda en historial
    a_old = st.record_attempt("LAT-01", outcome="failed", mode="camera",
                              camera={"source": "rf", "instance": "laboral", "id": "1",
                                      "name": "P"},
                              notes="evidencia revA")
    _renew(st, rev="revB", fp="fp-B")
    snap = st.status({})
    lat = next(c for c in snap["cards"] if c["id"] == "LAT-01")
    assert lat["status"] == "lista_para_probar"
    assert lat["attempt"] is None  # el intento de la revision vieja no es vigente
    assert any(a["id"] == a_old["id"] for a in snap["attempts"])  # pero se conserva


def test_renewal_http_endpoint_and_cli(tmp_path):
    state = default_state_path(str(tmp_path))
    st = _store(tmp_path)
    _to_gl_ready(st, rev="revA")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"git_revision": "b" * 40, "fingerprint": "fp-cli",
                                    "runtime": {"fingerprint": "rt"},
                                    "labui": {"fingerprint": "lab"},
                                    "model": {"sha256": "m", "hash_ok": True},
                                    "profile": {"version": "general-realtime/1"}}), encoding="utf-8")
    tool = os.path.join(LAB, "tools", "renew_gate.py")
    r = subprocess.run([sys.executable, tool, "--gate", "GL", "--state", state,
                        "--revision", "b" * 40, "--manifest", str(manifest),
                        "--check", "pytest runtime 95 passed",
                        "--reason", "revision tecnica vigente"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True
    assert out["gate_states"]["GL"] == "ready"
    assert out["ready"]["fingerprint"] == "fp-cli"
    assert out["ready"]["components"]["model_hash_ok"] is True
    # no se ha aprobado LAT-01 ni abierto G2
    snap = st.status({})
    assert snap["current_gate"] == "GL"
    lat = next(c for c in snap["cards"] if c["id"] == "LAT-01")
    assert lat["status"] == "lista_para_probar"
    assert all(c["status"] == "bloqueada" for c in snap["cards"] if c["gate"] == "G2")
