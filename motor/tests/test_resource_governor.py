"""Tests V3/F2: gestor dinámico de recursos y presupuesto global compartido.

Sin datos reales ni hardware: indicadores y reloj inyectados.
"""
from __future__ import annotations

import os
import threading
import time
import types

import pytest

from motor.core import resource_budget as rb
from motor.core import resource_governor as rg
from motor.core.resource_governor import (PRIORIDADES, MuestreadorSistema,
                                          ResourceGovernor, Umbrales,
                                          evaluar_indicadores, permite_prioridad)
from motor.core.resource_budget import PresupuestoGlobal, owner_id


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, d: float) -> None:
        self.t += float(d)


def _u(**kw) -> Umbrales:
    base = dict(intervalo_s=2.0, subida_muestras=3, bajada_estable_s=30.0)
    base.update(kw)
    return Umbrales(**base)


# ---------------------------------------------------------------------------
# Indicadores y estado efectivo
# ---------------------------------------------------------------------------


def test_estados_por_indicador_y_efectivo_mas_restrictivo():
    u = _u()
    assert rg.estado_por_cpu(50, u) == "NORMAL"
    assert rg.estado_por_cpu(75, u) == "MODERADO"
    assert rg.estado_por_cpu(90, u) == "ALTO"
    assert rg.estado_por_cpu(96, u) == "ALTO"  # V4.2/Q06: CPU no lleva a CRITICO
    assert rg.estado_por_cpu(None, u) is None

    assert rg.estado_por_psi(10, u) == "NORMAL"
    assert rg.estado_por_psi(30, u) == "ALTO"
    assert rg.estado_por_psi(55, u) == "ALTO"  # V4.2/Q06: PSI sostenido no es CRITICO
    assert rg.estado_por_latencia(2.0, u) == "NORMAL"
    assert rg.estado_por_latencia(9.0, u) == "ALTO"
    assert rg.estado_por_latencia(16.0, u) == "ALTO"
    assert rg.estado_por_latencia(50.0, u) == "CRITICO"
    assert rg.estado_por_broker(0.2, u) == "NORMAL"
    assert rg.estado_por_broker(0.65, u) == "ALTO"
    assert rg.estado_por_broker(0.90, u) == "CRITICO"
    assert rg.estado_por_memoria(16.0, u) == "NORMAL"
    assert rg.estado_por_memoria(6.0, u) == "ALTO"
    assert rg.estado_por_memoria(3.0, u) == "CRITICO"
    assert rg.estado_por_disco(100.0, u) == "NORMAL"
    assert rg.estado_por_disco(10.0, u) == "CRITICO"

    ev = evaluar_indicadores({"cpu_pct": 40, "psi_cpu_pct": 30}, u)
    assert ev["estado"] == "ALTO"
    assert "psi" in ev["motivos"]

    ev2 = evaluar_indicadores({
        "cpu_pct": 90, "broker_ratio": 0.9, "mem_available_gb": 12.0,
        "disk_free_gb": 100.0}, u)
    assert ev2["estado"] == "CRITICO"  # broker 0.9 → CRITICO, el más restrictivo

    # Indicadores ausentes/inválidos se ignoran (no se inventa estado).
    ev3 = evaluar_indicadores({"loadavg": 99.0}, u)
    assert ev3["estado"] == "NORMAL"


def test_critico_inmediato_por_memoria_o_disco():
    u = _u()
    ev = evaluar_indicadores({"mem_available_gb": 2.5}, u)
    assert ev["estado"] == "CRITICO" and ev["inmediato"] is True
    ev_d = evaluar_indicadores({"disk_free_gb": 5.0}, u)
    assert ev_d["estado"] == "CRITICO" and ev_d["inmediato"] is True
    # Memoria en nivel alto (<8 GB pero >=4 GB) NO es crítico inmediato.
    ev_a = evaluar_indicadores({"mem_available_gb": 6.0}, u)
    assert ev_a["estado"] == "ALTO" and ev_a["inmediato"] is False

    reloj = Clock(0.0)
    gov = ResourceGovernor(umbrales=u, reloj=reloj)
    gov.muestrear({"mem_available_gb": 3.0})
    assert gov.estado == "CRITICO"  # una sola muestra basta
    gov2 = ResourceGovernor(umbrales=u, reloj=Clock(0.0))
    gov2.muestrear({"disk_free_gb": 1.0})
    assert gov2.estado == "CRITICO"
    # Por memoria "alta" no se entra en crítico ni cambia en una muestra.
    gov3 = ResourceGovernor(umbrales=u, reloj=Clock(0.0))
    gov3.muestrear({"mem_available_gb": 6.0})
    assert gov3.estado == "NORMAL"


def test_cpu_sin_porcentaje_valido_no_decide_por_load_average():
    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    for i in range(5):
        gov.muestrear({"loadavg": 50.0, "cpu_pct": None},
                      ahora=i * 2.0)
    assert gov.estado == "NORMAL"
    assert gov.muestras == 5


# ---------------------------------------------------------------------------
# Histéresis
# ---------------------------------------------------------------------------


def test_subida_3_muestras_consecutivas_y_respeto_intervalo():
    reloj = Clock(0.0)
    gov = ResourceGovernor(umbrales=_u(), reloj=reloj)
    # Muestra 1 en t=0: aún NORMAL (cuenta 1)
    gov.muestrear({"cpu_pct": 75})
    assert gov.estado == "NORMAL" and gov._up_cuenta == 1
    # Llamada antes del intervalo (t=1): se ignora, no cuenta
    gov.muestrear({"cpu_pct": 75}, ahora=1.0)
    assert gov._up_cuenta == 1
    # t=2: cuenta 2
    gov.muestrear({"cpu_pct": 75}, ahora=2.0)
    assert gov.estado == "NORMAL" and gov._up_cuenta == 2
    # Si vuelve a normal se reinicia la cuenta
    gov.muestrear({"cpu_pct": 50}, ahora=4.0)
    assert gov._up_cuenta == 0
    # Tres consecutivas a MODERADO → sube
    for t in (6.0, 8.0, 10.0):
        gov.muestrear({"cpu_pct": 75}, ahora=t)
    assert gov.estado == "MODERADO"
    # Progresión a ALTO tras 3 muestras de CPU 90
    for t in (12.0, 14.0, 16.0):
        gov.muestrear({"cpu_pct": 90}, ahora=t)
    assert gov.estado == "ALTO"
    # CPU 96 no lleva a CRITICO (V4.2/Q06); la latencia extrema sí.
    for t in (18.0, 20.0, 22.0):
        gov.muestrear({"cpu_pct": 96}, ahora=t)
    assert gov.estado == "ALTO"
    for t in (24.0, 26.0, 28.0):
        gov.muestrear({"latency_p95_s": 50.0}, ahora=t)
    assert gov.estado == "CRITICO"


def test_bajada_un_nivel_tras_30s_estables_y_recuperacion_automatica():
    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    for t in (0.0, 2.0, 4.0):
        gov.muestrear({"latency_p95_s": 50.0}, ahora=t)
    assert gov.estado == "CRITICO"
    # Carga baja: no baja antes de 30 s estables.
    gov.muestrear({"cpu_pct": 50}, ahora=6.0)
    assert gov.estado == "CRITICO"
    gov.muestrear({"cpu_pct": 50}, ahora=34.0)
    assert gov.estado == "CRITICO"
    # A los 30 s desde el inicio de la estabilidad baja UN nivel.
    gov.muestrear({"cpu_pct": 50}, ahora=36.0)
    assert gov.estado == "ALTO"
    # Siguiente nivel necesita otros 30 s estables.
    gov.muestrear({"cpu_pct": 50}, ahora=50.0)
    assert gov.estado == "ALTO"
    gov.muestrear({"cpu_pct": 50}, ahora=66.0)
    assert gov.estado == "MODERADO"
    gov.muestrear({"cpu_pct": 50}, ahora=96.0)
    assert gov.estado == "NORMAL"
    # Historial de transiciones acotado y con causa.
    assert gov.transiciones
    assert all("de" in t and "a" in t and "causa" in t
               for t in gov.transiciones)


def test_subida_no_se_dispara_con_muestras_alternas():
    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    gov.muestrear({"cpu_pct": 90}, ahora=0)
    gov.muestrear({"cpu_pct": 50}, ahora=2)
    gov.muestrear({"cpu_pct": 90}, ahora=4)
    gov.muestrear({"cpu_pct": 50}, ahora=6)
    gov.muestrear({"cpu_pct": 90}, ahora=8)
    assert gov.estado == "NORMAL"
    assert gov._up_cuenta == 1


# ---------------------------------------------------------------------------
# Prioridades y saturación
# ---------------------------------------------------------------------------


def test_prioridades_orden_y_degradacion_reduce_mejoras_opcionales():
    assert PRIORIDADES["recepcion_video"] == 1
    assert PRIORIDADES["evidencia_minima"] == 2
    assert PRIORIDADES["primera_inferencia"] == 3
    assert PRIORIDADES["primera_recuperacion_sin_rostro"] == 4
    assert PRIORIDADES["mejora_resolucion"] == 5
    assert PRIORIDADES["capturas_adicionales"] == 6
    assert PRIORIDADES["restauracion"] == 7
    assert PRIORIDADES["reprocesamiento_historico"] == 8

    assert all(permite_prioridad("NORMAL", p) for p in range(1, 9))
    assert permite_prioridad("MODERADO", 5) and not permite_prioridad("MODERADO", 6)
    assert permite_prioridad("ALTO", 4) and not permite_prioridad("ALTO", 5)
    assert permite_prioridad("CRITICO", 2) and not permite_prioridad("CRITICO", 3)
    # Primeras capturas SIEMPRE permitidas (incluso crítico).
    assert permite_prioridad("CRITICO", 1)
    assert permite_prioridad("CRITICO", 2)

    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    gov.estado = "MODERADO"
    assert gov.max_prioridad() == 5
    assert gov.permite_prioridad(5) and not gov.permite_prioridad(6)
    assert not gov.pausar_mejoras()
    gov.estado = "ALTO"
    assert gov.pausar_mejoras() is True
    assert gov.permite_prioridad(3)  # primera inferencia permitida
    assert not gov.permite_prioridad(7)  # restauración bloqueada
    gov.estado = "CRITICO"
    assert gov.permite_prioridad(1) and not gov.permite_prioridad(3)


def test_saturacion_progresiva_y_snapshot():
    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    pasos = [
        (0.0, {"cpu_pct": 60, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (2.0, {"cpu_pct": 75, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (4.0, {"cpu_pct": 75, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (6.0, {"cpu_pct": 75, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (8.0, {"cpu_pct": 90, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (10.0, {"cpu_pct": 90, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
        (12.0, {"cpu_pct": 90, "psi_cpu_pct": 5, "broker_ratio": 0.2}),
    ]
    estados = []
    for t, ind in pasos:
        gov.muestrear(ind, ahora=t)
        estados.append(gov.estado)
    assert estados[0] == "NORMAL"
    assert estados[3] == "MODERADO"
    assert estados[-1] == "ALTO"
    snap = gov.snapshot()
    assert snap["estado"] == "ALTO"
    assert snap["max_prioridad"] == 4
    assert snap["permite_prioridades"] == [1, 2, 3, 4]
    assert snap["indicadores"]["cpu_pct"] == 90
    assert "umbrales" in snap


def test_umbrales_desde_entorno(monkeypatch):
    monkeypatch.setenv("RF_RESOURCE_CPU_MODERADO", "60")
    monkeypatch.setenv("RF_RESOURCE_CPU_CRITICO", "90")
    monkeypatch.setenv("RF_DISK_RESERVE_GB", "25")
    u = Umbrales.desde_entorno()
    assert u.cpu_moderado == 60.0
    assert u.cpu_critico == 90.0
    assert u.disco_reserva_gb == 25.0


# ---------------------------------------------------------------------------
# Muestreador del sistema (/proc y disco)
# ---------------------------------------------------------------------------


def test_muestreador_sistema_lee_cpu_psi_memoria_disco_sin_loadavg():
    stats = [
        "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n",
        "cpu  200 0 200 1200 0 0 0 0 0 0\ncpu0 100 0 100 600 0 0 0 0 0 0\n",
    ]
    llamadas = {"stat": 0}

    def lector(path):
        if path.endswith("/stat"):
            txt = stats[min(llamadas["stat"], len(stats) - 1)]
            llamadas["stat"] += 1
            return txt
        if path.endswith("/pressure/cpu"):
            return "some avg10=42.50 avg60=1.00 avg300=2.00 total=100\n"
        if path.endswith("/meminfo"):
            kb = 6 * 1024 * 1024
            return f"MemTotal: {16 * 1024 * 1024} kB\nMemAvailable: {kb} kB\n"
        return None

    disco = lambda ruta: types.SimpleNamespace(total=100 * rb.GB,
                                               free=40 * rb.GB)
    m = MuestreadorSistema(".", proc_root="/proc", lector=lector,
                           disco_fn=disco, reserva_gb=30.0)
    ind1 = m.leer()
    assert ind1["cpu_pct"] is None  # primera muestra: sin delta
    assert ind1["psi_cpu_pct"] == 42.5
    assert ind1["mem_available_gb"] == pytest.approx(6.0, abs=0.01)
    assert ind1["disk_free_gb"] == pytest.approx(40.0, abs=0.01)
    assert ind1["broker_ratio"] is None
    ind2 = m.leer(broker_pending=7, broker_max=10, latency_p95_s=9.5)
    # delta: total 600, idle 400 → uso 33.3 %
    assert ind2["cpu_pct"] == pytest.approx(33.33, abs=0.1)
    assert ind2["broker_ratio"] == 0.7
    assert ind2["latency_p95_s"] == 9.5
    assert "loadavg" not in ind2


# ---------------------------------------------------------------------------
# Presupuesto global compartido (F2 + F14A)
# ---------------------------------------------------------------------------


def test_presupuesto_global_compartido_entre_dos_establecimientos(tmp_path):
    ruta = str(tmp_path / "presupuesto.json")
    lim = {"buffer": 1000, "decoded": 2000, "candidates": 1000,
           "deferred": 10000}
    vivo = os.getpid()
    a = PresupuestoGlobal(ruta, limites=lim, ttl_s=30)
    b = PresupuestoGlobal(ruta, limites=lim, ttl_s=30)
    o1, o2 = owner_id(1, vivo), owner_id(3, vivo)
    r1 = a.reservar(o1, "buffer", 600, pid=vivo)
    assert r1["ok"] and r1["usado"] == 600 and r1["disponible"] == 400
    # El segundo establecimiento ve el presupuesto ya consumido.
    r2 = b.reservar(o2, "buffer", 600, pid=vivo)
    assert r2["ok"] is False and r2["motivo"] == "presupuesto_agotado"
    assert r2["disponible"] == 400
    r3 = b.reservar(o2, "buffer", 400, pid=vivo)
    assert r3["ok"] and r3["usado"] == 1000 and r3["disponible"] == 0
    r4 = b.reservar(o2, "buffer", 1, pid=vivo)
    assert r4["ok"] is False
    snap = a.snapshot()
    assert snap["usado"]["buffer"] == 1000
    assert set(snap["propietarios"]) == {o1, o2}
    # Liberar el primero devuelve capacidad al segundo.
    assert a.liberar(o1, "buffer")["liberado"] == 600
    r5 = b.reservar(o2, "buffer", 600, pid=vivo)
    assert r5["ok"] and r5["usado"] == 1000
    # Fijar reemplaza la reserva del propietario (no acumula).
    assert b.fijar(o2, "buffer", 100)["ok"]
    snap = b.snapshot()
    assert snap["usado"]["buffer"] == 100
    assert snap["disponible"]["buffer"] == 900


def test_presupuesto_atomico_concurrente_no_supera_limite(tmp_path):
    ruta = str(tmp_path / "presupuesto_conc.json")
    lim = {"buffer": 10 * 1000, "decoded": 0, "candidates": 0,
           "deferred": 0}
    resultados = []
    lock = threading.Lock()

    def worker(local):
        pres = PresupuestoGlobal(ruta, limites=lim, ttl_s=30)
        oid = owner_id(local, os.getpid())
        ok = 0
        for _ in range(20):
            r = pres.reservar(oid, "buffer", 1000, pid=os.getpid(),
                              ttl_s=30)
            if r["ok"]:
                ok += 1
        with lock:
            resultados.append(ok)

    hilos = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    total_concedidas = sum(resultados)
    snap = PresupuestoGlobal(ruta, limites=lim).snapshot()
    assert snap["usado"]["buffer"] <= lim["buffer"]
    assert snap["usado"]["buffer"] == total_concedidas * 1000
    assert snap["usado"]["buffer"] == lim["buffer"]


def test_presupuesto_recupera_procesos_terminados_y_ttl(tmp_path):
    ruta = str(tmp_path / "presupuesto_rec.json")
    reloj = Clock(1000.0)
    vivos = {111: True, 222: False}
    lim = {"buffer": 1000, "decoded": 1000, "candidates": 1000,
           "deferred": 1000}
    pres = PresupuestoGlobal(ruta, limites=lim, ttl_s=10.0, reloj=reloj,
                             comprobador_pid=lambda pid: vivos.get(pid, True))
    o_vivo, o_muerto, o_ttl = "rf:1:111", "rf:3:222", "rf:1:333"
    assert pres.reservar(o_vivo, "buffer", 300, pid=111)["ok"]
    assert pres.reservar(o_muerto, "buffer", 300, pid=222)["ok"]
    # El proceso muerto se recupera automáticamente en la siguiente operación.
    assert pres.reservar(o_ttl, "buffer", 300, pid=333, ttl_s=5.0)["ok"]
    snap = pres.snapshot()
    assert snap["usado"]["buffer"] == 600
    assert o_muerto not in snap["propietarios"]
    assert snap["stats"]["recuperados"] >= 1
    # Caducidad de o_ttl: se recupera al pasar su TTL.
    reloj.advance(6.0)
    rec = pres.recuperar()
    assert o_ttl in rec["owners_liberados"]
    assert rec["bytes_liberados"] == 300
    assert o_vivo not in rec["owners_liberados"]
    assert pres.snapshot()["usado"]["buffer"] == 300
    # El vivo puede renovar; si caduca también se libera automáticamente.
    pres.renovar(o_vivo, pid=111, ttl_s=5.0)
    reloj.advance(6.0)
    assert pres.reservar("rf:9:999", "buffer", 1000, pid=999)["ok"]
    assert pres.snapshot()["usado"]["buffer"] == 1000


def test_presupuesto_limites_desde_entorno_y_ampliacion(monkeypatch):
    for k in ("RF_RESOURCE_BUFFER_MB", "RF_RESOURCE_DECODED_MB",
              "RF_RESOURCE_CANDIDATES_MB", "RF_RESOURCE_DEFERRED_GB"):
        monkeypatch.delenv(k, raising=False)
    lim = rb.limites_desde_entorno()
    assert lim["buffer"] == 512 * rb.MB
    assert lim["decoded"] == 2048 * rb.MB
    assert lim["candidates"] == 512 * rb.MB
    assert lim["deferred"] == 5 * rb.GB
    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "2048")
    assert rb.limites_desde_entorno()["buffer"] == 2048 * rb.MB
    monkeypatch.setenv("RF_RESOURCE_BUFFER_MB", "9999")
    # Ampliable hasta 2 GB: se acota el máximo.
    assert rb.limites_desde_entorno()["buffer"] == 2048 * rb.MB


# ---------------------------------------------------------------------------
# Integración con runner / HQ / worker
# ---------------------------------------------------------------------------


def test_runner_expone_governor_y_storage_en_status(tmp_path, monkeypatch):
    monkeypatch.delenv("RF_STORAGE_PROTECTION", raising=False)
    from motor.stream_runner import StreamRunner
    from motor.core.resource_governor import MuestreadorSistema

    # Indicadores sanos inyectados: la prueba no depende de la carga real de
    # la máquina de desarrollo (p. ej. memoria disponible baja puntual).
    monkeypatch.setattr(MuestreadorSistema, "leer", lambda self, **kw: {
        "cpu_pct": 10.0, "psi_cpu_pct": 1.0, "latency_p95_s": 0.5,
        "broker_ratio": 0.1, "mem_available_gb": 16.0,
        "disk_free_gb": 100.0, "disk_reserve_gb": 30.0})

    r = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                     project_root=str(tmp_path), resource_governor=True,
                     storage_protection=False)
    st = r.status()
    assert "resources" in st
    assert st["resources"]["governor"]["enabled"] is True
    assert st["resources"]["governor"]["estado"] == "NORMAL"
    assert st["resources"]["storage"]["enabled"] is False
    assert "budget" in st["resources"]
    assert st["resources"]["budget"]["limites"]["buffer"] > 0

    r2 = StreamRunner([], mode="shadow", inference=False, prewarm=False,
                      project_root=str(tmp_path), resource_governor=False,
                      storage_protection=True)
    st2 = r2.status()
    assert st2["resources"]["governor"]["enabled"] is False
    assert st2["resources"]["storage"]["enabled"] is True
    assert "disco" in st2["resources"]["storage"]


def test_hq_manager_respeta_prioridad_del_governor():
    from motor.core.hq_capture import HQCaptureManager

    class GovNo:
        def permite_prioridad(self, prioridad):
            return prioridad <= 2

    mgr = HQCaptureManager(on_frame=lambda *a, **k: None, governor=GovNo())
    res = mgr.request("14", 1, "rtsp://u:p@h/s")
    assert res == "governor"
    assert mgr.stats["governor_limited"] == 1


def test_worker_omite_rescate_y_hq_cuando_governor_no_permite():
    from motor.stream_inference_worker import InferenceWorker

    class GovAlto:
        def permite_prioridad(self, prioridad):
            return prioridad <= 4

    w = InferenceWorker.__new__(InferenceWorker)
    w.resource_governor = GovAlto()
    w._rescue_maybe(None, None, "k", crop=None, frame=None,
                    camera_id="14", local_id=1, event_id="e",
                    frame_idx=0, bbox=[], ts=0.0)
    assert w.rescue_governor_skipped == 1
    w._queue_stream_hq({}, "persona", "foto")
    assert w.hq_governor_skipped == 1

    # En NORMAL sí llega a la lógica normal (no se corta por governor).
    class GovNormal:
        def permite_prioridad(self, prioridad):
            return True

    w2 = InferenceWorker.__new__(InferenceWorker)
    w2.resource_governor = GovNormal()
    # Sin cfg real falla dentro del try (capturado): no debe contar skip.
    try:
        w2._queue_stream_hq({}, "persona", "foto")
    except Exception:
        pass
    assert getattr(w2, "hq_governor_skipped", 0) == 0
