"""El aplicador persistente (--serve) debe ejecutar la consolidación pendiente."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from motor import clasificador as C
from motor import clasificador_queue as q


class _StopLoop(Exception):
    pass


def test_serve_ejecuta_consolidacion_pendiente(tmp_path, monkeypatch):
    llamadas = []
    monkeypatch.setattr(q, "write_pid", lambda *a, **k: None)
    monkeypatch.setattr(q, "heart_beat", lambda *a, **k: None)
    monkeypatch.setattr(q, "list_requests", lambda *a, **k: [])

    import motor.consolidar_nacidos as cons

    def _run_once(ruta, local_id, cfg, store, log=None, **kwargs):
        llamadas.append((ruta, str(local_id), cfg, store))
        return 0

    monkeypatch.setattr(cons, "run_once", _run_once)

    def _stop(_seconds):
        raise _StopLoop()

    monkeypatch.setattr(C.time, "sleep", _stop)
    monkeypatch.setattr(C, "_LOG_FILE", None)

    args = SimpleNamespace(ruta=str(tmp_path), local_id="1")
    cfg = SimpleNamespace(consolidate_interval_s=0.0)
    store = object()

    with pytest.raises(_StopLoop):
        C._serve(args, cfg, store, feedback=None)

    assert len(llamadas) == 1
    assert llamadas[0][:2] == (str(tmp_path), "1")
    assert llamadas[0][2] is cfg
    assert llamadas[0][3] is store
