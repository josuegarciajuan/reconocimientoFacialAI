"""Registro de objetos confirmados por una persona (spec 41).

Problema real (2026-12-09): una fotografía enmarcada sobre una mesa se detecta
como cara y el sistema creó **varias identidades** de la misma imagen inmóvil.
Bajar umbrales no lo arregla: el reconocedor responde "¿se parece a alguien?",
no "¿hay una persona delante?".

Este módulo mantiene, por instancia y cámara, **regiones confirmadas a mano**
donde se sabe que hay un objeto (foto, cartel, pantalla). Una detección cuyo
centro cae dentro de una región confirmada NO crea una identidad nueva: se
registra como evidencia de tipo `object` para poder auditarla.

Decisiones de diseño:

- **No es una lista negra facial.** La región se define para una cámara y una
  escena concretas; si la cámara se mueve o se retira el objeto, la región debe
  revocarse. Nunca bloquea a una persona que YA coincide con una identidad
  conocida (eso lo decide el llamador, no este módulo).
- **Conservador por defecto:** sin regiones registradas no cambia nada.
- **Trazable:** cada región guarda quién la confirmó, cuándo y por qué.
- **Sin dependencias nuevas:** JSON + filelock (ya usado en el proyecto).
"""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Iterable

try:  # filelock es dependencia del proyecto; si falta, se degrada sin lock
    from filelock import FileLock
except Exception:  # pragma: no cover
    FileLock = None  # type: ignore[assignment]


def registry_path(ruta: str, local_id: int | str) -> str:
    return os.path.join(str(ruta), "motor", "object_registry", f"{local_id}.json")


def _lock(path: str):
    if FileLock is None:
        return _NullLock()
    try:
        return FileLock(path + ".lock", timeout=10)
    except Exception:  # noqa: BLE001
        return _NullLock()


class _NullLock:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def load(ruta: str, local_id: int | str) -> list[dict]:
    """Regiones registradas (lista vacía si no hay fichero o está corrupto)."""
    path = registry_path(ruta, local_id)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    entries = data.get("objects") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)]


def save(ruta: str, local_id: int | str, entries: Iterable[dict]) -> None:
    path = registry_path(ruta, local_id)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {"schema": 1, "local_id": int(local_id),
               "objects": [e for e in entries if isinstance(e, dict)]}
    with _lock(path):
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def add(ruta: str, local_id: int | str, *, camera_id: str,
        bbox_norm: list[float], label: str = "objeto",
        confirmed_by: str = "humano", expires: float | None = None,
        note: str = "") -> dict:
    """Registra una región normalizada [x0, y0, x1, y1] en 0..1.

    `expires` (epoch) permite regiones temporales; `None` = sin caducidad.
    """
    x0, y0, x1, y1 = [float(v) for v in bbox_norm]
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError("bbox_norm debe ser [x0,y0,x1,y1] con 0<=x0<x1<=1")
    entry = {
        "id": uuid.uuid4().hex[:12],
        "camera_id": str(camera_id),
        "bbox_norm": [x0, y0, x1, y1],
        "label": str(label or "objeto"),
        "confirmed_by": str(confirmed_by or "humano"),
        "created": time.time(),
        "expires": (None if expires is None else float(expires)),
        "note": str(note or ""),
        "enabled": True,
    }
    entries = [e for e in load(ruta, local_id)]
    entries.append(entry)
    save(ruta, local_id, entries)
    return entry


def revoke(ruta: str, local_id: int | str, object_id: str) -> bool:
    """Desactiva una región por id. Devuelve True si la encontró."""
    entries = load(ruta, local_id)
    found = False
    for e in entries:
        if str(e.get("id")) == str(object_id):
            e["enabled"] = False
            e["revoked"] = time.time()
            found = True
    if found:
        save(ruta, local_id, entries)
    return found


def _active(entries: Iterable[dict], now: float | None = None) -> list[dict]:
    now = time.time() if now is None else float(now)
    out = []
    for e in entries:
        if not e.get("enabled", True):
            continue
        exp = e.get("expires")
        if exp is not None:
            try:
                if float(exp) <= now:
                    continue
            except (TypeError, ValueError):
                pass
        out.append(e)
    return out


def _normalize_bbox(bbox: Any, frame_shape: Any) -> list[float] | None:
    """Caja en píxeles -> [x0,y0,x1,y1] normalizados (0..1)."""
    if not bbox or len(bbox) < 4 or frame_shape is None:
        return None
    try:
        h = float(frame_shape[0])
        w = float(frame_shape[1])
    except (TypeError, ValueError, IndexError):
        return None
    if w <= 0 or h <= 0:
        return None
    try:
        x0, y0, x1, y1 = [float(v) for v in bbox[:4]]
    except (TypeError, ValueError):
        return None
    return [max(0.0, min(1.0, x0 / w)), max(0.0, min(1.0, y0 / h)),
            max(0.0, min(1.0, x1 / w)), max(0.0, min(1.0, y1 / h))]


def match_object(ruta: str, local_id: int | str, *, camera_id: str,
                 bbox: Any, frame_shape: Any,
                 margin: float = 0.02) -> dict | None:
    """Región confirmada que contiene el CENTRO de la detección (o None).

    Se compara el centro, no el solapamiento: una cara grande que asoma por el
    borde de la región no debe considerarse el objeto. `margin` ensancha la
    región en fracción de imagen para tolerar temblor de cámara.
    """
    norm = _normalize_bbox(bbox, frame_shape)
    if norm is None:
        return None
    cx = (norm[0] + norm[2]) / 2.0
    cy = (norm[1] + norm[3]) / 2.0
    cam = str(camera_id)
    for entry in _active(load(ruta, local_id)):
        if str(entry.get("camera_id") or "") != cam:
            continue
        try:
            ex0, ey0, ex1, ey1 = [float(v) for v in entry.get("bbox_norm") or []]
        except (TypeError, ValueError):
            continue
        m = max(0.0, float(margin))
        if (ex0 - m) <= cx <= (ex1 + m) and (ey0 - m) <= cy <= (ey1 + m):
            return entry
    return None
