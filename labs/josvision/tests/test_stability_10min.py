"""Prueba de estabilidad de 10 minutos (fuente sintetica, sin imagenes humanas).

Esta prueba NO se ejecuta por defecto porque dura 600 s reales. Para ejecutarla
honestamente (sin simular ni inferir a partir de pruebas cortas):

    JOSVISION_RUN_10MIN=1 pytest labs/josvision/tests/test_stability_10min.py -q

o directamente:

    python3 labs/josvision/tools/lease_stability.py --seconds 600 \
        --out docs/josvision/evidencia/realtime/lease-stability-600s.json

Mientras no se haya ejecutado de verdad, se declara PENDIENTE.
"""
import importlib.util
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.abspath(os.path.join(HERE, "..", "tools", "lease_stability.py"))


def _load_tool():
    spec = importlib.util.spec_from_file_location("lease_stability", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(os.environ.get("JOSVISION_RUN_10MIN") != "1",
                    reason="prueba de 10 min real: PENDIENTE salvo JOSVISION_RUN_10MIN=1")
def test_ten_minute_lease_stability_synthetic():
    mod = _load_tool()
    seconds = float(os.environ.get("JOSVISION_STABILITY_SECONDS", "600"))
    result = mod.run_stability(seconds, reconnect_every_s=30.0)
    assert result["passed"] is True, result
    assert result["runtime_count_max"] == 1
    assert result["lease_count_max"] == 1
    assert result["final_leases"] == 0 and result["final_runtimes"] == 0
