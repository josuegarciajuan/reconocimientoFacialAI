"""Pose de cámara del plano 3D: de píxel a rayo y de punto del mundo a píxel.

Compartido por la geometría de líneas, el renderizador de la maqueta y el
autocalibrador. Usa el MISMO modelo que `plano3d_geometry._cam_dir` (azimut y
elevación esféricos sobre el eje `rumbo`), de modo que todo lo que se ajusta
aquí se puede aplicar directamente a las líneas sin conversiones.

Convenciones (las de la maqueta):

* ejes: `x` derecha, `z` abajo (plano), `y` altura;
* `rumbo` en grados horarios desde +x (0 = +x, 90 = +z);
* `pitch` positivo = la cámara mira hacia abajo;
* `roll` positivo = giro de la imagen en sentido horario;
* `lente` = rectilinea | gran_angular | ojo_de_pez | equisolida.

Puro (solo `math`) salvo el uso de `plano3d_lente`.
"""

from __future__ import annotations

import math
from typing import Any

try:  # paquete (tests)
    from . import plano3d_lente as lente
except ImportError:  # CLI
    import plano3d_lente as lente  # type: ignore

CANVAS_W = 750.0
CANVAS_H = 562.0


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def cam_dir(yaw_deg: float, az: float, el: float) -> tuple[float, float, float]:
    """Dirección del rayo (mundo) para un azimut/elevación dados.

    Idéntica a `plano3d_geometry._cam_dir` (mismo modelo, cero deriva).
    """
    yaw = math.radians(yaw_deg)
    forward = (math.cos(yaw), 0.0, math.sin(yaw))
    right = (-math.sin(yaw), 0.0, math.cos(yaw))
    up = (0.0, 1.0, 0.0)
    ce, se, ca, sa = math.cos(el), math.sin(el), math.cos(az), math.sin(az)
    d = [forward[i] * ce * ca + right[i] * ce * sa + up[i] * se for i in range(3)]
    n = math.sqrt(sum(c * c for c in d)) or 1.0
    return (d[0] / n, d[1] / n, d[2] / n)


def direccion_a_angulos(d: tuple[float, float, float],
                        yaw_deg: float) -> tuple[float, float]:
    """Inversa exacta de `cam_dir`: dirección -> (az, el)."""
    yaw = math.radians(yaw_deg)
    forward = (math.cos(yaw), 0.0, math.sin(yaw))
    right = (-math.sin(yaw), 0.0, math.cos(yaw))
    fx = d[0] * forward[0] + d[1] * forward[1] + d[2] * forward[2]
    rx = d[0] * right[0] + d[1] * right[1] + d[2] * right[2]
    n = math.sqrt(sum(c * c for c in d)) or 1.0
    el = math.asin(max(-1.0, min(1.0, d[1] / n)))
    az = math.atan2(rx, fx)
    return (az, el)


# --------------------------------------------------------------------------
# Roll: giro de la imagen alrededor del centro (unidades isotrópicas)
# --------------------------------------------------------------------------

def _girar(u: float, v: float, roll_deg: float,
           aspecto: float) -> tuple[float, float]:
    if abs(roll_deg) < 1e-9:
        return (u, v)
    r = math.radians(roll_deg)
    x = (u - 0.5)
    y = (v - 0.5) / aspecto
    xr = x * math.cos(r) - y * math.sin(r)
    yr = x * math.sin(r) + y * math.cos(r)
    return (0.5 + xr, 0.5 + yr * aspecto)


def _aspecto(cam: dict, canvas: tuple[float, float]) -> float:
    asp = _num(cam.get("aspecto"), 0.0)
    if asp > 0.05:
        return asp
    return lente.aspecto_de(canvas)


def fov_v_de(cam: dict, fov_h: float, canvas: tuple[float, float] = (CANVAS_W, CANVAS_H)) -> float:
    fv = _num(cam.get("fov_v"), 0.0)
    if fv > 5.0:
        return fv
    return lente.fov_vertical(fov_h, _aspecto(cam, canvas))


def origen_de(cam: dict, cota: float) -> tuple[float, float, float]:
    return (_num(cam.get("x")), cota + max(0.3, _num(cam.get("alto"), 2.4)), _num(cam.get("z")))


# --------------------------------------------------------------------------
# Píxel -> rayo
# --------------------------------------------------------------------------

def rayo_de_pixel(cam: dict, u: float, v: float, cota: float = 0.0,
                  canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
                  fov_h: float | None = None,
                  fov_v: float | None = None,
                  lente_nombre: str | None = None) -> tuple[float, float, float]:
    """Dirección unitaria (mundo) del rayo que pasa por el píxel normalizado."""
    fh = _num(fov_h if fov_h is not None else cam.get("fov"), 68.0)
    fv = _num(fov_v, 0.0) if fov_v is not None else _num(cam.get("fov_v"), 0.0)
    if fv <= 5.0:
        fv = fov_v_de(cam, fh, canvas)
    asp = _aspecto(cam, canvas)
    roll = _num(cam.get("roll"))
    uu, vv = _girar(u, v, roll, asp)
    tipo = lente.normaliza_lente(lente_nombre or cam.get("lente"))
    az, el_rel = lente.pixel_a_angulos(uu, vv, fh, asp, tipo,
                                       _num(cam.get("k1")), _num(cam.get("k2")))
    el = -math.radians(_num(cam.get("pitch"))) + el_rel
    return cam_dir(_num(cam.get("rumbo")), az, el)


def suelo_de_pixel(cam: dict, u: float, v: float, cota: float,
                   canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
                   **kw: Any) -> tuple[float, float] | None:
    """Corte del rayo del píxel con el suelo de la planta (y = cota)."""
    ox, oy, oz = origen_de(cam, cota)
    dx, dy, dz = rayo_de_pixel(cam, u, v, cota, canvas, **kw)
    if dy >= -1e-6:
        return None
    t = (cota - oy) / dy
    if t <= 0.05:
        return None
    return (ox + dx * t, oz + dz * t)


# --------------------------------------------------------------------------
# Punto del mundo -> píxel
# --------------------------------------------------------------------------

def pixel_de_punto(cam: dict, p: tuple[float, float, float], cota: float = 0.0,
                   canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
                   fov_h: float | None = None,
                   fov_v: float | None = None,
                   lente_nombre: str | None = None,
                   tam: tuple[float, float] | None = None) -> tuple[float, float, float] | None:
    """Proyecta un punto del mundo al píxel normalizado (u, v) y su profundidad.

    Devuelve None si el punto queda detrás del plano de la cámara.
    """
    ox, oy, oz = origen_de(cam, cota)
    d = (p[0] - ox, p[1] - oy, p[2] - oz)
    n = math.sqrt(d[0] ** 2 + d[1] ** 2 + d[2] ** 2)
    if n < 1e-6:
        return None
    yaw = _num(cam.get("rumbo"))
    az, el = direccion_a_angulos(d, yaw)
    # Ángulo fuera del semiespacio frontal: se descarta.
    if math.cos(az) <= 1e-3:
        return None
    fh = _num(fov_h if fov_h is not None else cam.get("fov"), 68.0)
    fv = _num(fov_v, 0.0) if fov_v is not None else _num(cam.get("fov_v"), 0.0)
    if fv <= 5.0:
        fv = fov_v_de(cam, fh, canvas)
    asp = _aspecto(cam, canvas)
    tipo = lente.normaliza_lente(lente_nombre or cam.get("lente"))
    el_rel = el + math.radians(_num(cam.get("pitch")))
    if abs(el_rel) > math.radians(88.0):
        return None
    u, v = lente.angulos_a_pixel(az, el_rel, fh, asp, tipo,
                                 _num(cam.get("k1")), _num(cam.get("k2")))
    u, v = _girar(u, v, -_num(cam.get("roll")), asp)
    if tam:
        w, h = _num(tam[0]), _num(tam[1])
    else:
        w, h = canvas
    return (u * w, v * h, n)
