#!/usr/bin/env python3
"""Gestor dinámico de recursos (V3/F2) — estados, histéresis y prioridades.

Adapta el sistema a la carga sin colapsar. Indicadores (todos configurables):

- CPU (%)                 : umbrales 70 / 85 / 95 → MODERADO / ALTO / CRÍTICO.
- Presión CPU PSI (%)     : 25 / 50 → ALTO / CRÍTICO.
- Latencia P95 (s)        : 8 / 15 → ALTO / CRÍTICO.
- Ocupación broker (%)    : 60 / 85 → ALTO / CRÍTICO.
- Memoria disponible (GB) : < 8 / < 4 → ALTO / CRÍTICO (crítico inmediato).
- Disco libre (GB)        : < reserva (default 30 GB) o lleno → CRÍTICO inmediato.

Estado efectivo = **el más restrictivo de los indicadores válidos**.

Histéresis:
- muestreo cada 2 s;
- subir de estado tras **3 muestras consecutivas**;
- entrar **inmediatamente** en CRÍTICO ante memoria o disco insuficientes;
- reducir **un nivel** tras **30 s** estables en un estado peor;
- nunca se decide solo por load average (no se usa).

Orden de prioridades (se aplica al degradar):

1. recepción de vídeo
2. conservación de evidencia mínima
3. primera inferencia de cada evento
4. primera recuperación de una persona sin rostro
5. mejora de resolución
6. capturas adicionales
7. restauración
8. reprocesamientos históricos

| Estado | Prioridades permitidas |
|---|---|
| NORMAL | 1-8 |
| MODERADO | 1-5 |
| ALTO | 1-4 |
| CRÍTICO | 1-2 |
"""
from __future__ import annotations

import collections
import dataclasses
import os
import shutil
import time

from motor.core.resource_budget import (_cfg as _cfg_num, _cfg_bool,
                                        reserva_disco_gb)

ESTADOS = ("NORMAL", "MODERADO", "ALTO", "CRITICO")
_INDICE = {estado: i for i, estado in enumerate(ESTADOS)}

PRIORIDADES = {
    "recepcion_video": 1,
    "evidencia_minima": 2,
    "primera_inferencia": 3,
    "primera_recuperacion_sin_rostro": 4,
    "mejora_resolucion": 5,
    "capturas_adicionales": 6,
    "restauracion": 7,
    "reprocesamiento_historico": 8,
}
PRIORIDAD_MAX = {"NORMAL": 8, "MODERADO": 5, "ALTO": 4, "CRITICO": 2}

DEFAULT_INTERVAL_S = 2.0
DEFAULT_UP_MUESTRAS = 3
DEFAULT_DOWN_ESTABLE_S = 30.0


def governor_enabled() -> bool:
    """Flag de activación (`RF_RESOURCE_GOVERNOR`, off por defecto)."""
    return _cfg_bool("RF_RESOURCE_GOVERNOR", False)


def permite_prioridad(estado: str, prioridad) -> bool:
    """¿El estado permite trabajo de ``prioridad`` (1=imprescindible)?"""
    try:
        p = int(prioridad)
    except (TypeError, ValueError):
        return False
    return p <= int(PRIORIDAD_MAX.get(str(estado).upper(), 0))


@dataclasses.dataclass(frozen=True)
class Umbrales:
    """Umbrales configurables por entorno (``RF_RESOURCE_*``)."""
    cpu_moderado: float = 70.0
    cpu_alto: float = 85.0
    cpu_critico: float = 95.0
    psi_alto: float = 25.0
    psi_critico: float = 50.0
    latencia_alto_s: float = 8.0
    # V4.2/Q06: CRITICO solo si la latencia supera ampliamente el objetivo
    # (oficina <5 s, hotel <8 s; 45 s = "muy por encima").
    latencia_critico_s: float = 45.0
    broker_alto: float = 0.60
    broker_critico: float = 0.85
    mem_alto_gb: float = 8.0
    mem_critico_gb: float = 4.0
    disco_reserva_gb: float = 30.0
    intervalo_s: float = DEFAULT_INTERVAL_S
    subida_muestras: int = DEFAULT_UP_MUESTRAS
    bajada_estable_s: float = DEFAULT_DOWN_ESTABLE_S

    @classmethod
    def desde_entorno(cls) -> "Umbrales":
        return cls(
            cpu_moderado=_cfg_num("RF_RESOURCE_CPU_MODERADO", 70.0),
            cpu_alto=_cfg_num("RF_RESOURCE_CPU_ALTO", 85.0),
            cpu_critico=_cfg_num("RF_RESOURCE_CPU_CRITICO", 95.0),
            psi_alto=_cfg_num("RF_RESOURCE_PSI_ALTO", 25.0),
            psi_critico=_cfg_num("RF_RESOURCE_PSI_CRITICO", 50.0),
            latencia_alto_s=_cfg_num("RF_RESOURCE_LATENCIA_ALTO_S", 8.0),
            latencia_critico_s=_cfg_num("RF_RESOURCE_LATENCIA_CRITICO_S", 45.0),
            broker_alto=_cfg_num("RF_RESOURCE_BROKER_ALTO", 0.60),
            broker_critico=_cfg_num("RF_RESOURCE_BROKER_CRITICO", 0.85),
            mem_alto_gb=_cfg_num("RF_RESOURCE_MEM_ALTO_GB", 8.0),
            mem_critico_gb=_cfg_num("RF_RESOURCE_MEM_CRITICO_GB", 4.0),
            disco_reserva_gb=reserva_disco_gb(),
            intervalo_s=_cfg_num("RF_RESOURCE_INTERVAL_S", DEFAULT_INTERVAL_S),
            subida_muestras=int(_cfg_num("RF_RESOURCE_UP_MUESTRAS",
                                         DEFAULT_UP_MUESTRAS)),
            bajada_estable_s=_cfg_num("RF_RESOURCE_DOWN_ESTABLE_S",
                                      DEFAULT_DOWN_ESTABLE_S),
        )


def _num(valor):
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    return None


def estado_por_cpu(cpu_pct, u: Umbrales) -> str | None:
    v = _num(cpu_pct)
    if v is None:
        return None
    # V4.2/Q06: CPU alta sostenida es saturación que drena, no riesgo real:
    # el máximo por CPU es ALTO. CRITICO se reserva a memoria/disco/latencia
    # extrema/broker (riesgo de pérdida o colapso).
    if v >= u.cpu_alto:
        return "ALTO"
    if v >= u.cpu_moderado:
        return "MODERADO"
    return "NORMAL"


def estado_por_psi(psi_pct, u: Umbrales) -> str | None:
    v = _num(psi_pct)
    if v is None:
        return None
    # V4.2/Q06: PSI sostenido alto (servidor al límite pero que drena) → ALTO.
    if v >= u.psi_alto:
        return "ALTO"
    return "NORMAL"


def estado_por_latencia(latencia_s, u: Umbrales) -> str | None:
    v = _num(latencia_s)
    if v is None:
        return None
    if v >= u.latencia_critico_s:
        return "CRITICO"
    if v >= u.latencia_alto_s:
        return "ALTO"
    return "NORMAL"


def estado_por_broker(ocupacion, u: Umbrales) -> str | None:
    v = _num(ocupacion)
    if v is None:
        return None
    if v >= u.broker_critico:
        return "CRITICO"
    if v >= u.broker_alto:
        return "ALTO"
    return "NORMAL"


def estado_por_memoria(mem_gb, u: Umbrales) -> str | None:
    v = _num(mem_gb)
    if v is None:
        return None
    if v < u.mem_critico_gb:
        return "CRITICO"
    if v < u.mem_alto_gb:
        return "ALTO"
    return "NORMAL"


def estado_por_disco(disco_libre_gb, u: Umbrales) -> str | None:
    v = _num(disco_libre_gb)
    if v is None:
        return None
    if v <= 0.0 or v < u.disco_reserva_gb:
        return "CRITICO"
    return "NORMAL"


def evaluar_indicadores(indicadores: dict, u: Umbrales | None = None) -> dict:
    """Estado candidato (el más restrictivo) y motivos por indicador.

    Acepta bytes o GB en memoria/disco (`mem_available_bytes`,
    `disk_free_bytes`) además de `mem_available_gb`/`disk_free_gb`.
    """
    u = u or Umbrales.desde_entorno()
    ind = dict(indicadores or {})
    if ind.get("mem_available_gb") is None and ind.get("mem_available_bytes") is not None:
        try:
            ind["mem_available_gb"] = float(ind["mem_available_bytes"]) / (1024 ** 3)
        except (TypeError, ValueError):
            pass
    if ind.get("disk_free_gb") is None and ind.get("disk_free_bytes") is not None:
        try:
            ind["disk_free_gb"] = float(ind["disk_free_bytes"]) / (1024 ** 3)
        except (TypeError, ValueError):
            pass
    partes = {
        "cpu": estado_por_cpu(ind.get("cpu_pct"), u),
        "psi": estado_por_psi(ind.get("psi_cpu_pct"), u),
        "latencia": estado_por_latencia(ind.get("latency_p95_s"), u),
        "broker": estado_por_broker(ind.get("broker_ratio"), u),
        "memoria": estado_por_memoria(ind.get("mem_available_gb"), u),
        "disco": estado_por_disco(ind.get("disk_free_gb"), u),
    }
    validos = [e for e in partes.values() if e is not None]
    if ind.get("memoria_critica") is True or ind.get("disco_lleno") is True:
        validos.append("CRITICO")
    estado = max(validos, key=lambda e: _INDICE[e]) if validos else "NORMAL"
    motivos = [k for k, e in partes.items() if e == estado and e != "NORMAL"]
    if ind.get("memoria_critica") is True and "memoria" not in motivos:
        motivos.append("memoria")
    if ind.get("disco_lleno") is True and "disco" not in motivos:
        motivos.append("disco")
    inmediato = bool(
        (partes["memoria"] == "CRITICO"
         and ind.get("mem_available_gb") is not None)
        or (partes["disco"] == "CRITICO")
        or ind.get("memoria_critica") is True
        or ind.get("disco_lleno") is True)
    return {"estado": estado, "motivos": motivos, "por_indicador": partes,
            "inmediato": inmediato, "normalizado": ind}


class ResourceGovernor:
    """Máquina de estados con histéresis y prioridades."""

    def __init__(self, *, umbrales: Umbrales | None = None,
                 reloj=time.monotonic, enabled: bool = True) -> None:
        self.umbrales = umbrales or Umbrales.desde_entorno()
        self.reloj = reloj
        self.enabled = bool(enabled)
        self.estado = "NORMAL"
        self.indicadores: dict = {}
        self.ultimo_candidato: str | None = None
        self.motivos: list[str] = []
        self.muestras = 0
        self.transiciones: collections.deque = collections.deque(maxlen=100)
        self._ultima_muestra_ts: float | None = None
        # V4.1/R02.2: instante del último muestreo válido (reloj monotónico).
        # Si el ciclo de muestreo se detiene más allá de ``stale_after_s`` el
        # estado efectivo se vuelve conservador (no se interpreta la ausencia
        # de muestras como NORMAL).
        self._ultimo_muestreo_reloj: float | None = None
        self.stale_after_s = max(
            2.0, float(_cfg_num("RF_GOVERNOR_STALE_S",
                                4.0 * float(self.umbrales.intervalo_s or 2.0))))
        self._up_objetivo: str | None = None
        self._up_cuenta = 0
        self._down_desde: float | None = None
        self._down_objetivo: str | None = None
        self.actualizado_ts: float | None = None
        # V4.2/Q06: tiempo acumulado en cada estado (medición de saturación).
        self.tiempo_estados_s: dict[str, float] = {e: 0.0 for e in ESTADOS}
        self._estado_desde: float | None = None

    # -- prioridades -----------------------------------------------------
    @property
    def indice(self) -> int:
        return _INDICE[self.estado]

    def sample_age_s(self, ahora: float | None = None) -> float | None:
        """Edad (s) de la última muestra válida; ``None`` si nunca hubo."""
        if self._ultimo_muestreo_reloj is None:
            return None
        now = float(self.reloj() if ahora is None else ahora)
        return max(0.0, now - self._ultimo_muestreo_reloj)

    def estado_efectivo(self, ahora: float | None = None) -> str:
        """Estado aplicable: el declarado, o conservador si el muestreo paró.

        No se interpreta la ausencia de muestras como NORMAL: si hubo muestreo
        y éste lleva más de ``stale_after_s`` sin renovarse, se eleva al menos a
        ALTO para recortar trabajo opcional mientras se recupera el ciclo.
        Antes del primer muestreo se respeta el estado declarado (arranque y
        compatibilidad con pruebas que fijan ``estado`` directamente).
        """
        base = self.estado
        age = self.sample_age_s(ahora)
        if age is not None and age > self.stale_after_s:
            if _INDICE[base] < _INDICE["ALTO"]:
                return "ALTO"
        return base

    def max_prioridad(self) -> int:
        return int(PRIORIDAD_MAX.get(self.estado_efectivo(), 0))

    def permite_prioridad(self, prioridad) -> bool:
        return permite_prioridad(self.estado_efectivo(), prioridad)

    def pausar_mejoras(self) -> bool:
        """¿Deben pausarse las mejoras secundarias (resolución/HQ/restauración)?"""
        return self.estado_efectivo() in ("ALTO", "CRITICO")

    def permite_trickle(self, bucket: str = "generic", *, prioridad=None,
                        intervalo_s: float | None = None,
                        ahora: float | None = None) -> bool:
        """V4.8 C04: trabajo opcional ACOTADO cuando el estado es ALTO.

        El governor puede permanecer en ALTO de forma sostenida (latencia p95 o
        PSI altos por carga de la máquina) y antes eso bloqueaba PARA SIEMPRE
        los componentes de captura (rescate prioridad 7, AE/mejora prioridad 5,
        retro/mejor foto). Esta concesión de "goteo" permite como máximo un
        trabajo opcional por ``intervalo_s`` y bucket mientras el estado sea
        ALTO (nunca en CRITICO), de modo que el trabajo real y medible sigue
        ocurriendo sin inundar CPU.

        Si la prioridad ya está permitida normalmente devuelve True sin
        consumir cupo.
        """
        if prioridad is not None and self.permite_prioridad(prioridad):
            return True
        estado = self.estado_efectivo(ahora)
        if estado != "ALTO":
            return False
        if intervalo_s is None:
            try:
                intervalo_s = float(
                    os.environ.get("RF_RESOURCE_TRICKLE_S") or 15.0)
            except (TypeError, ValueError):
                intervalo_s = 15.0
        intervalo_s = max(1.0, float(intervalo_s))
        if ahora is None:
            try:
                now = float(self.reloj())
            except Exception:  # noqa: BLE001
                now = time.monotonic()
        else:
            now = float(ahora)
        store = getattr(self, "_trickle_last", None)
        if store is None:
            store = self._trickle_last = {}
        key = str(bucket or "generic")
        last = store.get(key)
        if last is not None and (now - float(last)) < intervalo_s:
            return False
        store[key] = now
        return True

    # -- transición ------------------------------------------------------
    def _anotar(self, ahora: float, nuevo: str, causa: str) -> None:
        anterior = self.estado
        self.estado = nuevo
        self.transiciones.append({
            "ts": round(float(ahora), 3), "de": anterior, "a": nuevo,
            "causa": causa})

    def muestrear(self, indicadores: dict, *, ahora: float | None = None,
                  forzar: bool = False) -> dict:
        """Consume una muestra de indicadores y aplica histéresis.

        Respeta el intervalo de muestreo (2 s por defecto): llamadas más
        rápidas no cambian el estado salvo ``forzar=True``.
        """
        now = float(self.reloj() if ahora is None else ahora)
        # Acumula tiempo en el estado actual antes de evaluar la transición.
        if self._estado_desde is not None:
            dt = max(0.0, now - self._estado_desde)
            if dt < 86400.0:
                self.tiempo_estados_s[self.estado] = float(
                    self.tiempo_estados_s.get(self.estado, 0.0)) + dt
        self._estado_desde = now
        if not self.enabled:
            ev = evaluar_indicadores(indicadores, self.umbrales)
            self.indicadores = ev["normalizado"]
            self._ultimo_muestreo_reloj = now
            return self.snapshot(ahora=now)
        if (not forzar and self._ultima_muestra_ts is not None
                and (now - self._ultima_muestra_ts)
                < self.umbrales.intervalo_s - 1e-9):
            return self.snapshot(ahora=now)
        self._ultima_muestra_ts = now
        self._ultimo_muestreo_reloj = now
        self.muestras += 1
        self.actualizado_ts = now
        ev = evaluar_indicadores(indicadores, self.umbrales)
        self.indicadores = ev["normalizado"]
        self.ultimo_candidato = ev["estado"]
        self.motivos = list(ev["motivos"])
        cand = ev["estado"]
        cur = self.indice
        cand_idx = _INDICE[cand]

        if ev["inmediato"] and cand == "CRITICO":
            self._up_objetivo = None
            self._up_cuenta = 0
            self._down_desde = None
            self._down_objetivo = None
            if self.estado != "CRITICO":
                self._anotar(now, "CRITICO", "inmediato:" + ",".join(
                    self.motivos or ["memoria/disco"]))
            return self.snapshot(ahora=now)

        if cand_idx > cur:
            self._down_desde = None
            self._down_objetivo = None
            if self._up_objetivo == cand:
                self._up_cuenta += 1
            else:
                self._up_objetivo = cand
                self._up_cuenta = 1
            if self._up_cuenta >= max(1, int(self.umbrales.subida_muestras)):
                self._anotar(now, cand, "subida:" + ",".join(self.motivos))
                self._up_objetivo = None
                self._up_cuenta = 0
        elif cand_idx < cur:
            self._up_objetivo = None
            self._up_cuenta = 0
            if self._down_desde is None:
                self._down_desde = now
                self._down_objetivo = cand
            else:
                # Si el candidato cambia pero sigue siendo más permisivo, se
                # mantiene el temporizador de estabilidad.
                self._down_objetivo = cand
            if (now - self._down_desde) >= self.umbrales.bajada_estable_s:
                nuevo_idx = max(cand_idx, cur - 1)
                nuevo = ESTADOS[nuevo_idx]
                self._anotar(now, nuevo, "bajada:" + ",".join(self.motivos))
                # Un solo nivel por ventana de estabilidad.
                self._down_desde = now if nuevo != cand else None
                if nuevo == cand:
                    self._down_objetivo = None
        else:
            self._up_objetivo = None
            self._up_cuenta = 0
            self._down_desde = None
            self._down_objetivo = None
        return self.snapshot(ahora=now)

    # -- informe ---------------------------------------------------------
    def snapshot(self, *, ahora: float | None = None) -> dict:
        now = float(self.reloj() if ahora is None else ahora)
        return {
            "enabled": self.enabled,
            "estado": self.estado,
            "indice": self.indice,
            "estado_efectivo": self.estado_efectivo(ahora=now),
            "sample_age_s": (round(age, 2)
                             if (age := self.sample_age_s(ahora=now)) is not None
                             else None),
            "stale_after_s": round(float(self.stale_after_s), 2),
            "estado_candidato": self.ultimo_candidato,
            "motivos": list(self.motivos),
            "max_prioridad": self.max_prioridad(),
            "permite_prioridades": [p for p in range(1, 9)
                                    if self.permite_prioridad(p)],
            "prioridades": dict(PRIORIDADES),
            "indicadores": dict(self.indicadores),
            "muestras": self.muestras,
            "subida_cuenta": self._up_cuenta,
            "subida_objetivo": self._up_objetivo,
            "bajada_desde": self._down_desde,
            "bajada_objetivo": self._down_objetivo,
            "actualizado_ts": self.actualizado_ts,
            "transiciones": list(self.transiciones)[-10:],
            "tiempo_estados_s": {
                e: round(float(self.tiempo_estados_s.get(e, 0.0)), 1)
                for e in ESTADOS},
            "tiempo_estado_actual_s": (
                round(max(0.0, now - self._estado_desde), 1)
                if self._estado_desde is not None else 0.0),
            "umbrales": dataclasses.asdict(self.umbrales),
        }


# ---------------------------------------------------------------------------
# Muestreador del sistema real (/proc, disco, broker, latencia inyectada)
# ---------------------------------------------------------------------------


def _leer_texto(path: str, lector=None) -> str | None:
    try:
        if lector is not None:
            return lector(path)
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


class MuestreadorSistema:
    """Lee CPU/PSI/memoria/disco del host (sin load average) y los entrega.

    Todos los accesos son inyectables para tests (``lector``, ``disco_fn``).
    La primera llamada no puede calcular CPU% (necesita dos muestras de
    ``/proc/stat``); devuelve ``cpu_pct=None`` y ese indicador se ignora.
    """

    def __init__(self, ruta: str = ".", *, proc_root: str = "/proc",
                 lector=None, disco_fn=None,
                 reserva_gb: float | None = None) -> None:
        self.ruta = ruta
        self.proc_root = proc_root
        self._lector = lector
        self._disco_fn = disco_fn or shutil.disk_usage
        self.reserva_gb = (reserva_disco_gb() if reserva_gb is None
                           else float(reserva_gb))
        self._prev_stat: tuple[int, int] | None = None

    def _cpu_pct(self) -> float | None:
        txt = _leer_texto(os.path.join(self.proc_root, "stat"), self._lector)
        if not txt:
            return None
        for linea in txt.splitlines():
            if not linea.startswith("cpu "):
                continue
            partes = [int(x) for x in linea.split()[1:9]]
            total = sum(partes)
            idle = partes[3] + (partes[4] if len(partes) > 4 else 0)
            prev = self._prev_stat
            self._prev_stat = (total, idle)
            if prev is None:
                return None
            dt = total - prev[0]
            di = idle - prev[1]
            if dt <= 0:
                return None
            return round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 2)
        return None

    def _psi_cpu(self) -> float | None:
        txt = _leer_texto(os.path.join(self.proc_root, "pressure", "cpu"),
                          self._lector)
        if not txt:
            return None
        for linea in txt.splitlines():
            if linea.startswith("some "):
                for tok in linea.split():
                    if tok.startswith("avg10="):
                        try:
                            return float(tok.split("=", 1)[1])
                        except ValueError:
                            return None
        return None

    def _mem_gb(self) -> float | None:
        txt = _leer_texto(os.path.join(self.proc_root, "meminfo"),
                          self._lector)
        if not txt:
            return None
        for linea in txt.splitlines():
            if linea.startswith("MemAvailable:"):
                try:
                    kb = float(linea.split()[1])
                    return round(kb / (1024 * 1024), 3)
                except (IndexError, ValueError):
                    return None
        return None

    def _disco_libre_gb(self) -> float | None:
        try:
            uso = self._disco_fn(self.ruta)
            free = getattr(uso, "free", None)
            if free is None and isinstance(uso, dict):
                free = uso.get("free")
            return round(float(free) / (1024 ** 3), 3)
        except OSError:
            return None

    def leer(self, *, broker_pending: int | None = None,
             broker_max: int | None = None,
             latency_p95_s: float | None = None) -> dict:
        broker_ratio = None
        try:
            if broker_pending is not None and broker_max:
                broker_ratio = round(float(broker_pending)
                                     / float(broker_max), 4)
        except (TypeError, ValueError, ZeroDivisionError):
            broker_ratio = None
        ind = {
            "cpu_pct": self._cpu_pct(),
            "psi_cpu_pct": self._psi_cpu(),
            "latency_p95_s": _num(latency_p95_s),
            "broker_ratio": broker_ratio,
            "mem_available_gb": self._mem_gb(),
            "disk_free_gb": self._disco_libre_gb(),
            "disk_reserve_gb": self.reserva_gb,
        }
        if ind["disk_free_gb"] is not None and \
                ind["disk_free_gb"] <= 0.0001:
            ind["disco_lleno"] = True
        return ind
