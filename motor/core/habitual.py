"""Ocupante habitual de una cámara — pipeline clásico (2026-12-21).

Problema
--------
Una persona sentada delante de una cámara (puesto de trabajo, `ojos` cámara 4)
produce crops que no alcanzan el margen de `match` (perfil, cabeza girada, poca
luz, otra pose). Con `RF_AUTOENROLL_NEW=1` cada veredicto `uncertain`/`review`
creaba una persona NUEVA: la misma persona acababa con decenas de fichas y
cientos de fotos.

Regla del ocupante habitual
---------------------------
El clasificador recuerda qué persona se asignó hace poco en cada cámara
(`motor/camera_memory/<local>.json`, runtime). Si un sub-clúster queda en
`new`/`uncertain`/`review` pero su mejor persona reciente en ESA cámara:

  - supera `habitual_min_cos` (default 0.40, muy por encima de un impostor), y
  - no va por detrás del mejor candidato global más de `habitual_tolerance`
    (0.02),

entonces se asigna a esa persona como `match` (rama `habitual`) en vez de crear
otra identidad. Si no se cumple, manda el criterio del proyecto: ante la duda,
duplicado (que el consolidador fusiona) antes que mezclar.

Funciones puras (`habitual_choice`) + almacén JSON pequeño (`CameraMemory`).
Todo es best-effort: ningún fallo de disco puede tumbar el clasificador.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Iterable

try:
    from filelock import FileLock
except Exception:  # pragma: no cover — sin filelock se degrada a solo hilos
    FileLock = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SCHEMA = 1
# Se olvidan los recuerdos más viejos que esto al volcar (días, no minutos).
_FORGET_AFTER_S = 24 * 3600.0
# Tamaño máximo de personas recordadas por cámara (las más recientes).
_MAX_PERSONS_PER_CAM = 64


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def habitual_choice(
    recent_persons: Iterable[str] | None,
    face_scores: dict[str, float] | None,
    best_score: float,
    *,
    min_cos: float = 0.40,
    tolerance: float = 0.02,
) -> tuple[str, float] | None:
    """Elige la persona habitual para un veredicto que NO es `match`.

    - `recent_persons`: cods asignados en ESTA cámara dentro de la ventana.
    - `face_scores`: {cod: score} de la galería para el sub-clúster actual.
    - `best_score`: mejor score global (`result.best_score`).

    Devuelve `(cod, score)` o None. Función pura (sin I/O).
    """
    recent = {str(c) for c in (recent_persons or ()) if c}
    if not recent or not face_scores:
        return None
    best_cod: str | None = None
    best_val = -1.0
    for cod, val in face_scores.items():
        if str(cod) not in recent:
            continue
        try:
            v = float(val)
        except (TypeError, ValueError):
            continue
        if v > best_val:
            best_cod, best_val = str(cod), v
    if best_cod is None:
        return None
    if best_val < float(min_cos):
        return None
    try:
        global_best = float(best_score)
    except (TypeError, ValueError):
        global_best = 0.0
    if best_val < global_best - float(tolerance):
        return None
    return best_cod, best_val


def memory_path(ruta: str, local_id: str | int) -> str:
    """`motor/camera_memory/<local>.json` (runtime, gitignored)."""
    return os.path.join(str(ruta or "."), "motor", "camera_memory",
                        f"{local_id}.json")


class CameraMemory:
    """Última persona asignada por cámara, con su instante (ts de la foto).

    Fichero pequeño; se lee y escribe bajo lock en cada operación (el
    clasificador puede correr en varios procesos, uno por grupo de cámaras).
    Estructura:
        {"schema": 1, "cameras": {"<cam>": {"<cod>": <ts_last>}}}
    """

    def __init__(self, ruta: str, local_id: str | int, window_s: float = 120.0):
        self.path = memory_path(ruta, local_id)
        self.window_s = float(window_s)

    def _lock(self):
        if FileLock is None:
            return _NullLock()
        try:
            return FileLock(self.path + ".lock", timeout=5)
        except Exception:  # noqa: BLE001
            return _NullLock()

    def _read(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 — sin fichero o corrupto => vacío
            return {}
        if not isinstance(data, dict) or int(data.get("schema", 0)) != SCHEMA:
            return {}
        cams = data.get("cameras")
        if not isinstance(cams, dict):
            return {}
        out: dict[str, dict[str, float]] = {}
        for cam, persons in cams.items():
            if not isinstance(persons, dict):
                continue
            clean: dict[str, float] = {}
            for cod, ts in persons.items():
                try:
                    clean[str(cod)] = float(ts)
                except (TypeError, ValueError):
                    continue
            if clean:
                out[str(cam)] = clean
        return out

    def _write(self, cams: dict[str, dict[str, float]]) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            payload = {"schema": SCHEMA, "cameras": cams}
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 — recordar es best-effort
            logger.warning("[habitual] no se pudo guardar %s: %s", self.path, exc)

    def remember(self, camera_id: str, person: str, ts: float | None = None) -> None:
        """Anota que `person` está en `camera_id` en el instante `ts`."""
        cam = str(camera_id or "")
        cod = str(person or "")
        if not cam or not cod:
            return
        now = float(ts if ts is not None else time.time())
        try:
            with self._lock():
                cams = self._read()
                persons = cams.get(cam) or {}
                persons[cod] = max(now, float(persons.get(cod, 0.0)))
                # poda: fuera los recuerdos viejos y los que sobran
                persons = {c: t for c, t in persons.items()
                           if now - t <= _FORGET_AFTER_S}
                if len(persons) > _MAX_PERSONS_PER_CAM:
                    keep = sorted(persons.items(), key=lambda kv: kv[1],
                                  reverse=True)[:_MAX_PERSONS_PER_CAM]
                    persons = dict(keep)
                cams[cam] = persons
                self._write(cams)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[habitual] remember(%s,%s) degradado: %s",
                           cam, cod, exc)

    def recent(self, camera_id: str, now: float | None = None) -> list[str]:
        """Cods vistos en `camera_id` dentro de la ventana (los más recientes)."""
        cam = str(camera_id or "")
        if not cam:
            return []
        t = float(now if now is not None else time.time())
        try:
            with self._lock():
                cams = self._read()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[habitual] recent(%s) degradado: %s", cam, exc)
            return []
        persons = cams.get(cam) or {}
        out = [(c, ts) for c, ts in persons.items()
               if abs(t - ts) <= self.window_s]
        out.sort(key=lambda kv: kv[1], reverse=True)
        return [c for c, _ in out]


_MEMORY_CACHE: dict[tuple[str, str, float], CameraMemory] = {}


def get_memory(ruta: str, local_id: str | int, window_s: float = 120.0) -> CameraMemory:
    """Instancia cacheada de `CameraMemory` por (ruta, local, ventana)."""
    key = (str(ruta), str(local_id), float(window_s))
    mem = _MEMORY_CACHE.get(key)
    if mem is None:
        mem = CameraMemory(ruta, local_id, window_s=window_s)
        _MEMORY_CACHE[key] = mem
    return mem
