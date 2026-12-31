"""V4.12 — el ledger durable no debe crecer sin freno en disco.

Se serializa ENTERO (JSON + fsync) en cada transición (agrupado 1/s) y el
fichero en `mail` había llegado a 2,2 MB con 2056 peticiones: era ~9 % del GIL
del runner y un fsync caro cada segundo. Se limita la retención de filas
terminales (`max_terminal` / RF_HQ_LEDGER_MAX_TERMINAL) y `to_dict` ya no usa
`dataclasses.asdict`.
"""
import json
import pathlib

from motor.core.hq_request_ledger import HQRequestLedger, RequestState
from motor.core.hq_history import HistoryConfig


def test_max_terminal_limita_el_tamano_del_ledger(tmp_path):
    path = str(tmp_path / "led.json")
    led = HQRequestLedger(path, max_terminal=16)
    for i in range(20):
        rid = f"r{i}"
        led.admit(rid, camera_id="1", session_key=f"1:1:{i}")
        led.transition(rid, "SNAPSHOT_RESERVED", reason="ok")
        led.transition(rid, "EXPIRED", reason="fin")
    assert len(led._reqs) <= 16
    assert len(led._terminal_order) <= 16
    # El fichero reflecta el recorte.
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    assert len(data["requests"]) <= 16
    # Las últimas siguen presentes (dedupe/ack tardío de lo reciente).
    assert "r19" in data["requests"]


def test_to_dict_no_usa_asdict_y_roundtrip():
    st = RequestState(request_id="x", revision=2, state="EXPIRED",
                      window_start=1.0, window_end=2.0, camera_id="7",
                      session_key="1:7:9", reason="r", attempts=3,
                      ack_count=1, published=True, created_at=10.0,
                      updated_at=11.0, revision_hashes=("a", "b"))
    d = st.to_dict()
    assert set(d) == {
        "request_id", "revision", "state", "window_start", "window_end",
        "camera_id", "session_key", "reason", "attempts", "ack_count",
        "published", "created_at", "updated_at", "revision_hashes"}
    assert d["revision_hashes"] == ["a", "b"]
    st2 = RequestState.from_dict(d)
    assert st2 == st


def test_config_lee_max_terminal_del_entorno(monkeypatch):
    monkeypatch.setenv("RF_HQ_LEDGER_MAX_TERMINAL", "64")
    cfg = HistoryConfig.from_env(cameras=4)
    assert cfg.ledger_max_terminal == 64
    monkeypatch.delenv("RF_HQ_LEDGER_MAX_TERMINAL", raising=False)
    cfg = HistoryConfig.from_env(cameras=4)
    assert cfg.ledger_max_terminal == 128
