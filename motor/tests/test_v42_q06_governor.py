"""RF V4.2/Q06 — governor recalibrado y presupuesto de segundo candidato."""
from __future__ import annotations

from types import SimpleNamespace

from motor.core.resource_governor import ResourceGovernor, Umbrales, evaluar_indicadores
from motor.stream_runner import StreamRunner


class Clock:
    def __init__(self, t=1000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, d):
        self.t += float(d)


def _u(**kw):
    base = dict(intervalo_s=2.0, subida_muestras=3, bajada_estable_s=30.0)
    base.update(kw)
    return Umbrales(**base)


def test_saturacion_sostenida_no_es_critico():
    u = _u()
    ev = evaluar_indicadores({
        "cpu_pct": 98.0, "psi_cpu_pct": 85.0, "mem_available_gb": 40.0,
        "disk_free_gb": 40.0, "broker_ratio": 0.2}, u)
    assert ev["estado"] == "ALTO", ev
    gov = ResourceGovernor(umbrales=u, reloj=Clock(0.0))
    for t in (0.0, 2.0, 4.0):
        gov.muestrear({"cpu_pct": 98.0, "psi_cpu_pct": 85.0,
                       "mem_available_gb": 40.0, "disk_free_gb": 40.0},
                      ahora=t)
    assert gov.estado == "ALTO"
    assert gov.permite_prioridad(2)  # evidencia mínima permitida


def test_critico_solo_por_riesgo_real():
    u = _u()
    assert evaluar_indicadores({"mem_available_gb": 2.0}, u)["estado"] == "CRITICO"
    assert evaluar_indicadores({"disk_free_gb": 10.0}, u)["estado"] == "CRITICO"
    assert evaluar_indicadores({"latency_p95_s": 50.0}, u)["estado"] == "CRITICO"
    assert evaluar_indicadores({"latency_p95_s": 20.0}, u)["estado"] == "ALTO"
    # Recuperación: memoria liberada baja por histéresis hasta NORMAL.
    gclk = Clock(0.0)
    gov = ResourceGovernor(umbrales=u, reloj=gclk)
    gov.muestrear({"mem_available_gb": 2.0, "disk_free_gb": 100.0})
    assert gov.estado == "CRITICO"
    for _ in range(4):
        gclk.advance(31.0)
        gov.muestrear({"mem_available_gb": 50.0, "disk_free_gb": 100.0,
                       "cpu_pct": 5.0, "psi_cpu_pct": 1.0}, forzar=True)
    assert gov.estado == "NORMAL"


def test_tiempo_por_estado_se_acumula():
    gclk = Clock(0.0)
    gov = ResourceGovernor(umbrales=_u(), reloj=gclk)
    for t in (0.0, 2.0, 4.0):
        gov.muestrear({"cpu_pct": 90.0}, ahora=t)
    assert gov.estado == "ALTO"
    gclk.t = 34.0
    gov.muestrear({"cpu_pct": 90.0}, ahora=34.0)
    snap = gov.snapshot(ahora=34.0)
    assert snap["tiempo_estados_s"]["NORMAL"] >= 3.0
    assert snap["tiempo_estados_s"]["ALTO"] >= 28.0
    assert snap["tiempo_estado_actual_s"] == 0.0


def test_presupuesto_segundo_candidato_una_por_evento_y_tasa():
    sr = StreamRunner(specs=[], mode="shadow")
    sr._gov_second_rate = 1.0
    sr._gov_second_burst = 1.0
    sr._gov_second_tokens = 1.0
    sr._gov_second_last = 0.0
    sr._gov_second_granted = {}
    c1 = SimpleNamespace(event_id="e1", priority=2, source="")
    c2 = SimpleNamespace(event_id="e1", priority=2, source="")
    c3 = SimpleNamespace(event_id="e2", priority=2, source="")
    assert sr._gov_permite_segundo(c1, now=100.0) is True
    assert sr._gov_permite_segundo(c2, now=100.1) is False  # 1 por evento
    assert sr._gov_second_duplicate_blocked == 1
    assert sr._gov_permite_segundo(c3, now=100.2) is False  # sin token
    assert sr._gov_second_rate_limited == 1
    assert sr._gov_permite_segundo(c3, now=101.0) is True   # recarga 1/s
    assert sr._gov_second_allowed == 2


def test_primera_captura_siempre_protegida_en_critico():
    gov = ResourceGovernor(umbrales=_u(), reloj=Clock(0.0))
    gov.estado = "CRITICO"
    assert gov.permite_prioridad(1)
    assert gov.permite_prioridad(2)
    assert not gov.permite_prioridad(5)
