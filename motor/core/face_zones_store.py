"""Persistencia de las zonas de caras — motor/core/face_zones_store.py

Un fichero JSON por (local, cámara) en
``<ruta_proyecto>/motor/calib/face_zones/<local>/<cam>.json``. Escritura
atómica (tmp + ``os.replace``) y caché en memoria por ruta + ``mtime``/tamaño
para no releer el fichero en cada frame de inferencia.

Reglas de robustez (nunca romper el pipeline por esto):
- un fichero corrupto o ilegible devuelve un modelo VACÍO (no lanza);
- el guardado sostiene un lock de proceso por ruta: varios hilos pueden
  pedirlo a la vez sin entrelazar escrituras;
- la carpeta ``motor/calib`` es runtime (gitignored): aquí solo se lee/escribe.
"""
from __future__ import annotations

import json
import os
import threading

from motor.core.face_zones import FaceZoneModel

# Lock por ruta absoluta (protege tmp+replace y la caché entre hilos).
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

# Caché en memoria: ruta -> (mtime_ns, size, modelo)
_CACHE: dict[str, tuple[int, int, FaceZoneModel]] = {}
_CACHE_LOCK = threading.Lock()


def _lock_for(path: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[path] = lock
        return lock


def ruta_zonas(ruta_proyecto: str, local_id, camera_id) -> str:
    """Ruta canónica del JSON de una cámara."""
    local = str(int(local_id)) if str(local_id).strip() else "1"
    cam = str(camera_id)
    return os.path.join(
        os.path.abspath(str(ruta_proyecto)), "motor", "calib", "face_zones",
        local, f"{cam}.json")


def _stat_key(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def cargar(ruta_proyecto: str, local_id, camera_id, *,
           force: bool = False) -> FaceZoneModel:
    """Carga (con caché) el modelo de la cámara. Nunca lanza.

    Si el fichero no existe, está corrupto o tiene un formato inesperado,
    devuelve un ``FaceZoneModel`` vacío.
    """
    path = ruta_zonas(ruta_proyecto, local_id, camera_id)
    key = _stat_key(path)
    if not force and key is not None:
        with _CACHE_LOCK:
            cached = _CACHE.get(path)
        if cached is not None and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
    model = FaceZoneModel(camera_id=str(camera_id))
    if key is not None:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                model = FaceZoneModel.from_dict(data)
                # La cámara manda: el fichero podría haberse copiado mal.
                model.camera_id = str(camera_id)
        except (OSError, ValueError, TypeError, KeyError):
            model = FaceZoneModel(camera_id=str(camera_id))
    with _CACHE_LOCK:
        if key is not None:
            _CACHE[path] = (key[0], key[1], model)
        else:
            _CACHE.pop(path, None)
    return model


def guardar(model: FaceZoneModel, ruta_proyecto: str, local_id, camera_id) -> bool:
    """Guarda el modelo de forma atómica. Devuelve True si escribió.

    Serializa dentro del lock de la ruta; si el disco falla devuelve False y
    deja el fichero anterior intacto (tmp + replace no truncaría el bueno).
    """
    path = ruta_zonas(ruta_proyecto, local_id, camera_id)
    lock = _lock_for(path)
    with lock:
        try:
            data = model.to_dict()
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return False
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(path + ".tmp"):
                    os.remove(path + ".tmp")
            except OSError:
                pass
            return False
        key = _stat_key(path)
        with _CACHE_LOCK:
            if key is not None:
                _CACHE[path] = (key[0], key[1], model)
        return True


def reset(ruta_proyecto: str, local_id, camera_id) -> bool:
    """Borra el fichero del modelo y su caché. Devuelve True si existía."""
    path = ruta_zonas(ruta_proyecto, local_id, camera_id)
    lock = _lock_for(path)
    existed = False
    with lock:
        try:
            os.remove(path)
            existed = True
        except OSError:
            existed = False
        with _CACHE_LOCK:
            _CACHE.pop(path, None)
    return existed


def clear_cache() -> None:
    """Vacía la caché en memoria (tests / recarga manual)."""
    with _CACHE_LOCK:
        _CACHE.clear()
