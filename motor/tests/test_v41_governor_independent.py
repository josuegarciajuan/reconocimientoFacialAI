"""RF V4.1/R02 — governor independiente, latido y flock acotado.

Verifica que:
- el flock del presupuesto global NO bloquea indefinidamente (antes colgaba el
  hilo principal/estado y reiniciaba en bucle);
- el governor se muestrea en un ciclo propio independiente de ``status()``;
- la ausencia de muestras se trata como estado conservador (nunca NORMAL).
"""
from __future__ import annotations

import fcntl
import time

from motor.core.resource_budget import PresupuestoGlobal
from motor.core.resource_governor import ResourceGovernor, Umbrales


class _Clock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_flock_acotado_no_bloquea_indefinidamente(tmp_path):
    pres = PresupuestoGlobal(str(tmp_path / "budget.json"))
    pres.lock_timeout_s = 0.2
    # Otro descriptor mantiene el flock exclusivo (simula otro proceso/lock).
    lock = open(pres._lock_path, "a+", encoding="utf-8")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        r = pres.reservar("rf:1:1", "buffer", 10)
        dt = time.monotonic() - t0
        assert r["ok"] is False and r.get("motivo") == "lock_timeout"
        assert dt < 1.0, "el flock debe rendirse en ~timeout, no colgarse"
        snap = pres.snapshot()
        assert snap["ok"] is False and snap.get("motivo") == "lock_timeout"
        ren = pres.renovar_proceso(pid=1)
        assert ren["ok"] is False
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def test_flock_liberado_concede_normal(tmp_path):
    pres = PresupuestoGlobal(str(tmp_path / "budget.json"))
    r = pres.reservar("rf:1:1", "buffer", 1024)
    assert r["ok"] is True
    snap = pres.snapshot()
    assert snap["ok"] is True and snap["usado"]["buffer"] >= 1024


def test_governor_muestra_obsoleta_es_conservadora():
    clk = _Clock(0.0)
    gov = ResourceGovernor(
        umbrales=Umbrales(intervalo_s=2.0), reloj=clk)
    # Antes de muestrear se respeta el estado declarado (compat arranque).
    assert gov.estado_efectivo() == "NORMAL"
    gov.muestrear({"cpu_pct": 10.0})
    assert gov.estado == "NORMAL"
    assert gov.estado_efectivo() == "NORMAL"
    # El ciclo deja de muestrear: pasado el umbral, estado efectivo conservador.
    clk.t = gov.stale_after_s + 5.0
    assert gov.estado == "NORMAL"  # declarado intacto
    assert gov.estado_efectivo() == "ALTO"
    assert gov.max_prioridad() == 4
    assert gov.pausar_mejoras() is True
    # Una muestra nueva lo devuelve a la normalidad.
    gov.muestrear({"cpu_pct": 10.0})
    assert gov.estado_efectivo() == "NORMAL"


def test_governor_snapshot_expone_edad_y_efectivo():
    clk = _Clock(0.0)
    gov = ResourceGovernor(umbrales=Umbrales(intervalo_s=2.0), reloj=clk)
    gov.muestrear({"cpu_pct": 90.0})
    snap = gov.snapshot()
    assert "estado_efectivo" in snap and "sample_age_s" in snap
    assert snap["stale_after_s"] >= 2.0


def _runner_governor(tmp_path, monkeypatch):
    from motor.core.resource_governor import MuestreadorSistema
    from motor.stream_runner import StreamRunner

    monkeypatch.delenv("RF_STORAGE_PROTECTION", raising=False)
    monkeypatch.setattr(MuestreadorSistema, "leer", lambda self, **kw: {
        "cpu_pct": 10.0, "psi_cpu_pct": 1.0, "latency_p95_s": 0.5,
        "broker_ratio": 0.1, "mem_available_gb": 16.0,
        "disk_free_gb": 100.0, "disk_reserve_gb": 30.0})
    return StreamRunner([], mode="shadow", inference=False, prewarm=False,
                        project_root=str(tmp_path), resource_governor=True,
                        storage_protection=False)


def test_status_no_muestrea_el_governor(tmp_path, monkeypatch):
    """status() no debe depender de muestrear/renovar (R02.2)."""
    r = _runner_governor(tmp_path, monkeypatch)
    st = r.status()
    assert "resources" in st
    # Llamar a status() no incrementa las muestras del governor.
    assert r.resource_governor.muestras == 0


def test_ciclo_gobernador_independiente_del_estado(tmp_path, monkeypatch):
    import threading

    r = _runner_governor(tmp_path, monkeypatch)
    stop = threading.Event()
    th = threading.Thread(target=r._governor_loop, args=(stop,), daemon=True)
    th.start()
    try:
        # Espera a que el ciclo propio muestree sin llamar a status().
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and r.resource_governor.muestras < 1:
            time.sleep(0.05)
    finally:
        stop.set()
        th.join(timeout=2.0)
    assert r.resource_governor.muestras >= 1
    assert r._last_gov_sample_mono is not None
