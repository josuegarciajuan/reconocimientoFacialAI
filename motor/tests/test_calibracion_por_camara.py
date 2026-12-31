"""Parámetros de reconocimiento POR CÁMARA (docs/specs/31).

Cubre las tres piezas que hacen que un umbral dependa de la instalación física
de cada cámara sin cambiar el comportamiento global:

1. `Config.for_camera()`: whitelist + coerción + rangos; sin overrides devuelve
   el MISMO objeto (idéntico comportamiento al global).
2. `ContextoCamara`: la config efectiva es thread-local (el pool comparte hilos).
3. `config_para_camara()`: lee `camaras.calib` (vía ws.php) con caché y fallback
   silencioso a la config global.
"""
from __future__ import annotations

import threading

from motor.core.camara_calib import (
    ContextoCamara,
    calib_por_camara,
    config_para_camara,
    invalidar_cache,
)
from motor.core.config import Config


def test_for_camera_sin_overrides_devuelve_el_mismo_objeto():
    cfg = Config()
    assert cfg.for_camera(None) is cfg
    assert cfg.for_camera({}) is cfg
    assert cfg.for_camera({"clave_inventada": 3}) is cfg


def test_for_camera_aplica_solo_claves_permitidas_y_rangos():
    cfg = Config()
    otra = cfg.for_camera({
        "face_min_side": 34,
        "pitch_frontal": 38.5,
        "clave_inventada": 99,
        "identity_max_pitch": 500,   # fuera de rango -> se descarta
        "min_sharpness": "no-numero",
    })
    assert otra.face_min_side == 34
    assert otra.pitch_frontal == 38.5
    assert otra.identity_max_pitch == cfg.identity_max_pitch   # rango
    assert otra.min_sharpness == cfg.min_sharpness             # coerción fallida
    assert not hasattr(otra, "clave_inventada")
    # El objeto original NUNCA se muta (config global intacta).
    assert cfg.face_min_side == 52


def test_for_camera_coacciona_flotantes_a_entero():
    cfg = Config()
    otra = cfg.for_camera({"face_min_side": "40"})
    assert otra.face_min_side == 40 and isinstance(otra.face_min_side, int)


class _Dueno:
    """Dueño mínimo de un `ContextoCamara` (mismo contrato que los reales)."""

    def __init__(self, base, por_camara):
        self._base_cfg = base
        self._cfg_for = lambda cam: por_camara.get(cam, base)
        self._tls = threading.local()

    @property
    def cfg(self):
        return getattr(getattr(self, "_tls", None), "cfg",
                       getattr(self, "_base_cfg", None))


def test_contexto_camara_es_thread_local_y_se_restaura():
    base = Config()
    por_cam = {"21": base.for_camera({"identity_max_pitch": 55})}
    dueno = _Dueno(base, por_cam)
    visto = {}

    def hilo_cam21():
        with ContextoCamara(dueno, "21"):
            visto["21"] = dueno.cfg.identity_max_pitch
        visto["21_fuera"] = dueno.cfg.identity_max_pitch

    def hilo_base():
        visto["base"] = dueno.cfg.identity_max_pitch

    t1 = threading.Thread(target=hilo_cam21)
    t2 = threading.Thread(target=hilo_base)
    t1.start(); t2.start(); t1.join(); t2.join()

    assert visto["21"] == 55
    assert visto["21_fuera"] == base.identity_max_pitch
    assert visto["base"] == base.identity_max_pitch


def test_config_para_camara_usa_cache_y_fallback(monkeypatch, tmp_path):
    cfg = Config()
    invalidar_cache(str(tmp_path))
    monkeypatch.setattr(
        "motor.core.camara_calib._leer_ws",
        lambda raiz: {"21": {"face_min_side": 30}, "22": {"basura": 1}})
    assert config_para_camara(cfg, "21", str(tmp_path)).face_min_side == 30
    # Cámara sin overrides válidos -> mismo objeto global.
    assert config_para_camara(cfg, "22", str(tmp_path)) is cfg
    # Cámara desconocida -> mismo objeto global.
    assert config_para_camara(cfg, "99", str(tmp_path)) is cfg
    # La caché evita volver a consultar ws.php: una segunda lectura no re-ejecuta.
    llamadas = []
    monkeypatch.setattr("motor.core.camara_calib._leer_ws",
                        lambda raiz: llamadas.append(1) or {})
    assert calib_por_camara(str(tmp_path)) == {
        "21": {"face_min_side": 30}, "22": {"basura": 1}}
    assert llamadas == []


def test_config_para_camara_sin_id_devuelve_cfg():
    cfg = Config()
    assert config_para_camara(cfg, None) is cfg
    assert config_para_camara(cfg, 0) is cfg


def test_caducidad_refresca_en_fondo_sin_bloquear(monkeypatch, tmp_path):
    """V4.12: al caducar el TTL se sirve el valor vigente y el `php ws.php`
    (segundos) corre en un hilo: `calib_por_camara` entra en `identity.decide`
    bajo el candado de decisión y no puede bloquear las pistas."""
    import time
    from motor.core import camara_calib as cc

    invalidar_cache(str(tmp_path))
    llamadas = {"n": 0}

    def lector_lento(raiz):
        llamadas["n"] += 1
        time.sleep(0.25)                      # simula el PHP síncrono
        return {"21": {"face_min_side": 10 * llamadas["n"]}}

    monkeypatch.setattr(cc, "_leer_ws", lector_lento)
    # Primera lectura: síncrona (una sola vez).
    assert calib_por_camara(str(tmp_path)) == {"21": {"face_min_side": 10}}
    # Forzar caducidad conservando el valor previo.
    raiz = str(tmp_path)
    cc._cache[raiz] = (time.time() - cc._CACHE_TTL - 1,
                       {"21": {"face_min_side": 10}})
    t0 = time.time()
    r = calib_por_camara(raiz)
    dt = time.time() - t0
    assert r == {"21": {"face_min_side": 10}}     # valor vigente, sin esperar
    assert dt < 0.1, f"bloqueó {dt:.2f}s al refrescar"
    # El refresco en segundo plano acaba actualizando la caché.
    for _ in range(100):
        if cc._cache[raiz][1].get("21", {}).get("face_min_side") == 20:
            break
        time.sleep(0.02)
    assert cc._cache[raiz][1] == {"21": {"face_min_side": 20}}
    assert llamadas["n"] == 2
