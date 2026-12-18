#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Perfil de etapas por lote (F16).

Barato y sin dependencias: los puntos calientes hacen

    _t = time.time(); <trabajo>; PROF.add("clave", time.time() - _t)

y el bucle del aplicador emite una línea JSON por lote con los ms acumulados.
Sirve para decidir QUÉ mover al pool antes de tocar el pipeline.
"""
from __future__ import annotations

import json
import os
import threading
import time


class Profiler:
    def __init__(self):
        self._acc: dict[str, float] = {}
        self._lock = threading.Lock()

    def add(self, key: str, seconds: float) -> None:
        if seconds is None:
            return
        try:
            secs = max(0.0, float(seconds))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._acc[key] = self._acc.get(key, 0.0) + secs

    def reset(self) -> None:
        with self._lock:
            self._acc = {}

    def snapshot(self) -> dict[str, float]:
        with self._lock:
            return dict(self._acc)

    def emit(self, path: str | None, **fields) -> None:
        """Escribe {ts, ...fields, ms:{clave: ms}} y resetea."""
        acc = self.snapshot()
        record = {"ts": time.time(), "ms": {k: round(v * 1000.0, 1) for k, v in acc.items()}}
        record.update(fields or {})
        if path:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass
        self.reset()


PROF = Profiler()


# ---------------------------------------------------------------------------
# Perfilado por etapa con wall + CPU (F1/V3)
# ---------------------------------------------------------------------------
#
# `Profiler` (arriba) acumula solo ms medios por lote para F16. Para localizar
# saturación en V3 se necesita, por etapa: **tiempo de reloj y de CPU por
# separado**, con media, P50, P95, máximo y nº de llamadas. `StageProfiler`
# guarda una ventana acotada de muestras (deque) por etapa y calcula los
# percentiles solo al consultar (`snapshot()`), por lo que el coste por llamada
# es un par de `perf_counter`/`process_time` (~1 µs).
#
# Desactivado por defecto: `RF_STAGE_PROFILE=0`. Sin flag, los puntos de
# instrumentación no se instalan (wrappers directos) o `StageProfiler.add`
# retorna de inmediato, sin degradar el rendimiento.

import collections as _collections
import math as _math

_TRUTHY = {"1", "true", "yes", "on", "si", "sí"}
STAGE_PROFILE_ENV = "RF_STAGE_PROFILE"


def cpu_now() -> float:
    """CPU efectiva del HILO actual (evita medir el proceso entero).

    ``time.process_time()`` suma la CPU de todos los hilos del proceso: en un
    runner con decenas de hilos (42 cámaras + inferencia + supervisores) inflaba
    las etapas con el trabajo de los demás. ``thread_time()`` atribuye el coste
    a quien ejecuta la etapa.
    """
    try:
        return time.thread_time()
    except AttributeError:  # pragma: no cover — plataformas sin thread_time
        return time.process_time()


def stage_profile_enabled() -> bool:
    """¿Está activo el perfilado por etapa (`RF_STAGE_PROFILE`)? Default no."""
    return os.environ.get(STAGE_PROFILE_ENV, "").strip().lower() in _TRUTHY


def _percentil(valores: list[float], p: float) -> float:
    if not valores:
        return 0.0
    v = sorted(valores)
    idx = int(round(p * (len(v) - 1)))
    return v[max(0, min(len(v) - 1, idx))]


class StageProfiler:
    """Estadística por etapa (wall y CPU) con ventana acotada de muestras."""

    def __init__(self, *, enabled: bool = True, max_samples: int = 512):
        self.enabled = bool(enabled)
        self.max_samples = max(8, int(max_samples))
        self._muestras: dict[str, _collections.deque] = {}
        self._llamadas: dict[str, int] = {}
        self._lock = threading.Lock()

    def add(self, stage: str, wall_s: float, cpu_s: float | None = None) -> None:
        if not self.enabled:
            return
        try:
            w = max(0.0, float(wall_s))
        except (TypeError, ValueError):
            return
        try:
            c = max(0.0, float(wall_s if cpu_s is None else cpu_s))
        except (TypeError, ValueError):
            c = w
        with self._lock:
            cola = self._muestras.get(stage)
            if cola is None:
                cola = _collections.deque(maxlen=self.max_samples)
                self._muestras[stage] = cola
            cola.append((w, c))
            self._llamadas[stage] = self._llamadas.get(stage, 0) + 1

    def add_ms(self, stage: str, wall_ms: float, cpu_ms: float | None = None) -> None:
        self.add(stage, float(wall_ms) / 1000.0,
                 None if cpu_ms is None else float(cpu_ms) / 1000.0)

    def reset(self) -> None:
        with self._lock:
            self._muestras = {}
            self._llamadas = {}

    def snapshot(self) -> dict[str, dict]:
        """Por etapa: media/P50/P95/máximo de reloj y CPU + nº de llamadas."""
        if not self.enabled:
            return {}
        with self._lock:
            copia = {k: list(v) for k, v in self._muestras.items()}
            llamadas = dict(self._llamadas)
        out: dict[str, dict] = {}
        for stage, muestras in copia.items():
            if not muestras:
                continue
            wall = [m[0] * 1000.0 for m in muestras]
            cpu = [m[1] * 1000.0 for m in muestras]
            n = int(llamadas.get(stage, len(muestras)))
            out[str(stage)] = {
                "n": n,
                "n_muestras": len(muestras),
                "mean_ms": round(sum(wall) / len(wall), 3),
                "p50_ms": round(_percentil(wall, 0.50), 3),
                "p95_ms": round(_percentil(wall, 0.95), 3),
                "max_ms": round(max(wall), 3),
                "cpu_mean_ms": round(sum(cpu) / len(cpu), 3),
                "cpu_p50_ms": round(_percentil(cpu, 0.50), 3),
                "cpu_p95_ms": round(_percentil(cpu, 0.95), 3),
                "cpu_max_ms": round(max(cpu), 3),
            }
        return out

    def calls(self, stage: str | None = None):
        with self._lock:
            if stage is None:
                return dict(self._llamadas)
            return int(self._llamadas.get(stage, 0))


#: Registro de perfiladores por proceso (uno compartido por nombre).
_PROFILERS: dict[str, StageProfiler] = {}
_PROFILERS_LOCK = threading.Lock()


def get_stage_profiler(name: str = "stream", *,
                       enabled: bool | None = None) -> StageProfiler:
    """Perfilador compartido por nombre (se crea una vez por proceso)."""
    if enabled is None:
        enabled = stage_profile_enabled()
    with _PROFILERS_LOCK:
        prof = _PROFILERS.get(name)
        if prof is None:
            prof = StageProfiler(enabled=bool(enabled))
            _PROFILERS[name] = prof
        elif enabled:
            prof.enabled = True
        return prof


def peek_stage_profiler(name: str = "stream") -> StageProfiler | None:
    with _PROFILERS_LOCK:
        return _PROFILERS.get(name)


def reset_stage_profilers(name: str | None = None) -> None:
    with _PROFILERS_LOCK:
        if name is None:
            _PROFILERS.clear()
        else:
            _PROFILERS.pop(name, None)


def snapshot_stage_profilers() -> dict[str, dict]:
    """Snapshot agregado de todos los perfiladores activos del proceso."""
    with _PROFILERS_LOCK:
        items = list(_PROFILERS.items())
    out: dict[str, dict] = {}
    for nombre, prof in items:
        snap = prof.snapshot()
        if snap:
            out[nombre] = snap
    return out


def medir(prof: StageProfiler | None, stage: str, fn, *args, **kwargs):
    """Ejecuta ``fn`` midiendo reloj y CPU si ``prof`` está activo.

    Sin perfilador (o desactivado) llama directamente a ``fn`` sin tomar
    tiempos: cero coste más allá de un ``if``.
    """
    if prof is None or not prof.enabled:
        return fn(*args, **kwargs)
    t_wall = time.perf_counter()
    t_cpu = cpu_now()
    try:
        return fn(*args, **kwargs)
    finally:
        prof.add(stage, time.perf_counter() - t_wall,
                 cpu_now() - t_cpu)
