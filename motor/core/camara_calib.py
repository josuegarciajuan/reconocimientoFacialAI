"""Overrides de reconocimiento POR CÁMARA (`camaras.calib`, docs/specs/31).

Los umbrales de tamaño de cara, pose, nitidez y pistas dependen de la
instalación física de cada cámara (altura, inclinación/pitch, distancia,
óptica, fps). El panel los guarda en la columna JSON `camaras.calib`; este
módulo los lee (vía `ws.php calib_camaras`, sin drivers de BD en Python) y los
aplica sobre la configuración global con `Config.for_camera()`.

Contrato:
- Si no hay columna, la BD no responde o el JSON está vacío, el resultado es
  EXACTAMENTE la config global (no cambia ningún comportamiento).
- La lectura está cacheada `TTL` segundos: el stream no consulta la BD por
  fotograma. Un cambio aplicado en el panel se propaga en <= TTL.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time

from motor.core.config import Config

_CACHE_TTL = 60.0
_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, dict]]] = {}
# V4.12: raíces con refresco en curso (evita lanzar dos refrescos a la vez).
_refreshing: set[str] = set()


def _refrescar_en_fondo(raiz: str) -> None:
    """Relee los overrides en un hilo aparte y actualiza la caché.

    V4.12: `calib_por_camara` se llama desde `identity.decide`, DENTRO del
    candado de decisión. Al caducar el TTL hacía `php ws.php calib_camaras`
    síncrono (segundos en máquina cargada) y bloqueaba todas las pistas:
    `decide` p95 6 s y espera de candado ~1,1 s por evento. Ahora se sirve el
    valor vigente y la lectura se hace fuera del camino crítico.
    """
    try:
        datos = _leer_ws(raiz)
    except Exception:  # noqa: BLE001 — se mantiene el valor anterior
        with _cache_lock:
            _refreshing.discard(raiz)
        return
    with _cache_lock:
        _cache[raiz] = (time.time(), datos)
        _refreshing.discard(raiz)


def calib_por_camara(ruta: str | None = None) -> dict[str, dict]:
    """{camera_id: {clave: valor}} con los overrides vigentes (cacheado)."""
    raiz = os.path.abspath(ruta or os.path.join(os.path.dirname(__file__), "..", ".."))
    ahora = time.time()
    with _cache_lock:
        hit = _cache.get(raiz)
        if hit is not None and (ahora - hit[0]) < _CACHE_TTL:
            return hit[1]
        if hit is not None:
            # Caducado: servir lo vigente y refrescar en segundo plano.
            if raiz not in _refreshing:
                _refreshing.add(raiz)
                try:
                    threading.Thread(
                        target=_refrescar_en_fondo, args=(raiz,),
                        daemon=True, name="calib-refresh").start()
                except Exception:  # noqa: BLE001 — sin hilo, valor vigente
                    _refreshing.discard(raiz)
            return hit[1]

    # Primera lectura (sin valor previo): se hace síncrona una sola vez.
    datos = _leer_ws(raiz)
    with _cache_lock:
        _cache[raiz] = (ahora, datos)
    return datos


def invalidar_cache(ruta: str | None = None) -> None:
    """Olvida la caché (tests o tras aplicar calibración en el mismo proceso)."""
    raiz = os.path.abspath(ruta or os.path.join(os.path.dirname(__file__), "..", ".."))
    with _cache_lock:
        _cache.pop(raiz, None)


def _leer_ws(raiz: str) -> dict[str, dict]:
    try:
        proc = subprocess.run(
            ["php", os.path.join(raiz, "ws.php"), "calib_camaras"],
            capture_output=True, text=True, timeout=30, cwd=raiz,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        data = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    salida: dict[str, dict] = {}
    for cam, calib in data.items():
        if isinstance(calib, dict) and calib:
            salida[str(cam)] = calib
    return salida


class ContextoCamara:
    """Context manager que fija la config de una cámara SOLO en el hilo actual.

    El objeto dueño debe exponer `_base_cfg`, `_cfg_for(cam)` y `_tls`
    (`threading.local`), y su atributo `cfg` debe leer `_tls.cfg`. Lo usan el
    servicio de identidad y el worker de inferencia, que comparten hilo entre
    cámaras y no deben pisarse la configuración (docs/specs/31).
    """

    __slots__ = ("_dueno", "_cam", "_prev")

    def __init__(self, dueno, camera_id):
        self._dueno = dueno
        self._cam = camera_id
        self._prev = None

    def __enter__(self):
        self._prev = getattr(self._dueno._tls, "cfg", None)
        if self._cam in (None, "", 0, "0"):
            self._dueno._tls.cfg = self._dueno._base_cfg
        else:
            self._dueno._tls.cfg = self._dueno._cfg_for(str(self._cam))
        return self._dueno

    def __exit__(self, *exc) -> bool:
        if self._prev is None:
            # Deja el hilo SIN override para que `cfg` caiga a la base global.
            try:
                del self._dueno._tls.cfg
            except AttributeError:
                pass
        else:
            self._dueno._tls.cfg = self._prev
        return False


def config_para_camara(cfg: Config, camera_id: str | int | None,
                       ruta: str | None = None) -> Config:
    """`cfg` con los overrides de esa cámara ya aplicados (o `cfg` intacto)."""
    if camera_id in (None, "", 0, "0"):
        return cfg
    calib = calib_por_camara(ruta).get(str(camera_id))
    return cfg.for_camera(calib)
