"""Modelos de lente del plano 3D — rectilínea, gran angular y ojo de pez.

Convierte entre el píxel normalizado de un fotograma (u, v en 0..1) y la
dirección del rayo en el marco de la cámara, expresada como
`(az, el)` en radianes:

* `az` — ángulo horizontal respecto al eje óptico (positivo a la derecha);
* `el` — elevación respecto al eje óptico (positivo hacia arriba).

El marco de la cámara es +x derecha, +y arriba, +z hacia delante. Ese par
`(az, el)` es justo lo que consume `plano3d_geometry._cam_dir()`, así que el
resto del cálculo (rumbo, inclinación, corte con el suelo) no depende del tipo
de lente.

Lentes soportadas (`LENTES`):

* `rectilinea`  — proyección pinhole pura (por defecto). Idéntica al cálculo
  histórico, de modo que las maquetas ya calculadas no cambian.
* `gran_angular`— pinhole + distorsión radial `k1, k2` (modelo de Brown
  simplificado). Si `k1 = k2 = 0` se comporta como `rectilinea`.
* `ojo_de_pez`  — proyección equidistante (`r = f·θ`).
* `equisolida`  — proyección equisólida (`r = 2f·sen(θ/2)`).

El módulo es PURO (solo `math`) y no depende de OpenCV, de la BD ni de numpy.
Es la pieza que se testea con ida y vuelta píxel→rayo→píxel.
"""

from __future__ import annotations

import math
from typing import Any

LENTES = ("rectilinea", "gran_angular", "ojo_de_pez", "equisolida")
LENTE_POR_DEFECTO = "rectilinea"

# Relación de aspecto del lienzo del trazador de líneas (750×562).
ASPECTO_LIENZO = 750.0 / 562.0

_TOL = 1e-9


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def normaliza_lente(nombre: Any) -> str:
    """Devuelve una lente válida; cualquier cosa rara cae a rectilínea."""
    n = str(nombre or "").strip().lower().replace(" ", "_")
    alias = {
        "rectilinea": "rectilinea",
        "rectilínea": "rectilinea",
        "pinhole": "rectilinea",
        "normal": "rectilinea",
        "gran_angular": "gran_angular",
        "granangular": "gran_angular",
        "gran-angular": "gran_angular",
        "wide": "gran_angular",
        "ojo_de_pez": "ojo_de_pez",
        "ojo_de_pez_equidistante": "ojo_de_pez",
        "fisheye": "ojo_de_pez",
        "equidistante": "ojo_de_pez",
        "equisolida": "equisolida",
        "equisólida": "equisolida",
    }
    return alias.get(n, LENTE_POR_DEFECTO)


def _mitad_tan(fov_h_deg: float) -> float:
    """tan(fov_h/2) acotado a un rango razonable (10°..180°)."""
    fov = max(10.0, min(179.0, _num(fov_h_deg, 68.0)))
    return math.tan(math.radians(fov) / 2.0)


def _distorsion(x: float, y: float, k1: float, k2: float) -> tuple[float, float]:
    """Modelo directo (sin distorsión → con distorsión)."""
    r2 = x * x + y * y
    f = 1.0 + k1 * r2 + k2 * r2 * r2
    return (x * f, y * f)


def _sin_distorsion(xd: float, yd: float, k1: float, k2: float,
                    iteraciones: int = 12) -> tuple[float, float]:
    """Invierte `_distorsion` por punto fijo (suficiente para k1,k2 moderados)."""
    if abs(k1) < 1e-12 and abs(k2) < 1e-12:
        return (xd, yd)
    x, y = xd, yd
    for _ in range(iteraciones):
        r2 = x * x + y * y
        f = 1.0 + k1 * r2 + k2 * r2 * r2
        if abs(f) < 1e-9:
            break
        x, y = xd / f, yd / f
    return (x, y)


def _direccion(az: float, el: float) -> tuple[float, float, float]:
    ce = math.cos(el)
    return (math.sin(az) * ce, math.sin(el), math.cos(az) * ce)


def _angulos(dx: float, dy: float, dz: float) -> tuple[float, float]:
    if dz <= _TOL:
        # Rayo a 90° o por detrás: se acota para no generar ángulos infinitos.
        dz = _TOL
    return (math.atan2(dx, dz), math.atan2(dy, math.hypot(dx, dz)))


# --------------------------------------------------------------------------
# Píxel normalizado -> (az, el)
# --------------------------------------------------------------------------

def pixel_a_angulos(u: float, v: float, fov_h_deg: float,
                    aspecto: float = ASPECTO_LIENZO,
                    lente: Any = LENTE_POR_DEFECTO,
                    k1: float = 0.0, k2: float = 0.0) -> tuple[float, float]:
    """Ray de la cámara para el píxel normalizado `(u, v)` en 0..1.

    `aspecto` = ancho / alto del fotograma REAL (no del lienzo). `u` y `v` ya
    vienen normalizados, así que el lienzo 4:3 estirado sobre un fotograma
    16:9 sigue funcionando: sólo cambia la escala vertical del rayo.
    """
    u = _num(u, 0.5)
    v = _num(v, 0.5)
    asp = _num(aspecto, ASPECTO_LIENZO)
    if asp <= 0.05:
        asp = ASPECTO_LIENZO
    tipo = normaliza_lente(lente)
    tan_h = _mitad_tan(fov_h_deg)
    tan_v = tan_h / asp

    if tipo in ("rectilinea", "gran_angular"):
        xd = (2.0 * u - 1.0) * tan_h
        yd = (2.0 * v - 1.0) * tan_v
        x, y = (xd, yd) if tipo == "rectilinea" else _sin_distorsion(
            xd, yd, _num(k1), _num(k2))
        # v crece hacia abajo en la imagen; `el` es positivo hacia arriba.
        return _angulos(x, -y, 1.0)

    # Lentes ojo de pez: el rayo se construye en píxeles isotrópicos.
    px = (2.0 * u - 1.0) * 0.5          # medio ancho normalizado
    py = (2.0 * v - 1.0) * 0.5 / asp    # medio alto normalizado (isotrópico)
    r = math.hypot(px, py)
    if r < _TOL:
        return (0.0, 0.0)
    phi = math.atan2(py, px)
    fov_rad = math.radians(max(10.0, min(179.0, _num(fov_h_deg, 68.0))))
    if tipo == "ojo_de_pez":
        theta = r * fov_rad        # r=0.5 -> theta=fov/2
    else:  # equisolida: r = 2 f sen(theta/2), f calibrado en r=0.5
        f = 0.5 / (2.0 * math.sin(fov_rad / 4.0))
        arg = min(1.0, r / (2.0 * f))
        theta = 2.0 * math.asin(arg)
    # Dirección real del rayo y sus ángulos respecto al eje óptico.
    dx = math.sin(theta) * math.cos(phi)
    dy = -math.sin(theta) * math.sin(phi)  # phi crece hacia abajo en la imagen
    dz = math.cos(theta)
    return _angulos(dx, dy, dz)


# --------------------------------------------------------------------------
# (az, el) -> píxel normalizado (inversa; usada por tests y previsualizaciones)
# --------------------------------------------------------------------------

def angulos_a_pixel(az: float, el: float, fov_h_deg: float,
                    aspecto: float = ASPECTO_LIENZO,
                    lente: Any = LENTE_POR_DEFECTO,
                    k1: float = 0.0, k2: float = 0.0) -> tuple[float, float]:
    """Inversa de `pixel_a_angulos`. Devuelve (u, v) normalizados."""
    asp = _num(aspecto, ASPECTO_LIENZO)
    if asp <= 0.05:
        asp = ASPECTO_LIENZO
    tipo = normaliza_lente(lente)
    tan_h = _mitad_tan(fov_h_deg)
    tan_v = tan_h / asp
    dx, dy, dz = _direccion(_num(az), _num(el))

    if tipo in ("rectilinea", "gran_angular"):
        if dz <= _TOL:
            dz = _TOL
        x, y = dx / dz, -dy / dz   # invierte el eje vertical de la imagen
        if tipo == "gran_angular":
            x, y = _distorsion(x, y, _num(k1), _num(k2))
        u = 0.5 + (x / tan_h) / 2.0
        v = 0.5 + (y / tan_v) / 2.0
        return (u, v)

    theta = math.acos(max(-1.0, min(1.0, dz)))
    phi = math.atan2(-dy, dx)
    fov_rad = math.radians(max(10.0, min(179.0, _num(fov_h_deg, 68.0))))
    if tipo == "ojo_de_pez":
        r = theta / fov_rad
    else:
        f = 0.5 / (2.0 * math.sin(fov_rad / 4.0))
        r = 2.0 * f * math.sin(theta / 2.0)
    px = r * math.cos(phi)
    py = r * math.sin(phi)
    return (0.5 + px, 0.5 + py * asp)


def fov_vertical(fov_h_deg: float, aspecto: float = ASPECTO_LIENZO) -> float:
    """FOV vertical (grados) para una lente rectilínea y un aspecto dados."""
    asp = _num(aspecto, ASPECTO_LIENZO)
    if asp <= 0.05:
        asp = ASPECTO_LIENZO
    return math.degrees(2.0 * math.atan(_mitad_tan(fov_h_deg) / asp))


def aspecto_de(canvas: tuple[float, float] | None,
               fotograma: tuple[float, float] | None = None) -> float:
    """Aspecto del fotograma si se conoce; si no, el del lienzo del trazador."""
    if fotograma:
        w, h = _num(fotograma[0]), _num(fotograma[1])
        if w > 1 and h > 1:
            return w / h
    if canvas:
        w, h = _num(canvas[0]), _num(canvas[1])
        if w > 1 and h > 1:
            return w / h
    return ASPECTO_LIENZO
