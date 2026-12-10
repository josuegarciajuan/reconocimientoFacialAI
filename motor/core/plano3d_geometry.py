"""Geometría del plano 3D — posición de líneas de vigilancia (v2, 2026-12-09).

Convierte una línea dibujada sobre la imagen de una cámara al segmento/polilínea
que ocupa sobre la superficie transitable de la maqueta 3D.

Correcciones v2 respecto a la primera versión:

* **Altura correcta**: la cámara está a `cota_de_planta + alto_de_montaje`, no a
  `alto` como coordenada mundial (antes las cámaras de la planta 1 quedaban por
  debajo del suelo y el rayo nunca cortaba).
* **Escala de croquis**: las líneas del plano (`lineas_plano`) viven en el lienzo
  750×562, mientras `plano_px`/la maqueta usan la resolución real del croquis
  (p. ej. 1500×1130). Se convierte antes de aplicar la afinidad.
* **Afinidad completa**: `plano_px -> (x,z)` se ajusta con 6 parámetros
  (rotación + escala + traslación), no con dos escalas independientes.
* **Homografía opcional**: si la cámara se ha calibrado con correspondencias
  suelo↔imagen, la línea se resuelve invirtiendo la homografía (mucho más fiable
  que suponer la inclinación).
* **Polilínea**: el resultado puede tener varios puntos (`puntos`), recortados a
  la planta. `ax..bz` se mantienen como extremos para compatibilidad.

El módulo es PURO (solo `math`): se puede importar y testear sin OpenCV ni BD.
El CLI lee un JSON por stdin y escribe un JSON por stdout.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any

try:  # paquete (tests: motor.core.plano3d_geometry)
    from . import plano3d_lente as lente
except ImportError:  # ejecución directa como CLI (sys.path[0] = motor/core)
    import plano3d_lente as lente  # type: ignore

CANVAS_W = 750.0
CANVAS_H = 562.0
ALGORITMO_VERSION = 3


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Álgebra lineal mínima (sin numpy): resolve A·x = b por eliminación gaussiana.
# --------------------------------------------------------------------------

def solve_linear(a: list[list[float]], b: list[float]) -> list[float] | None:
    n = len(a)
    if n == 0 or len(b) != n:
        return None
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        if piv != col:
            m[col], m[piv] = m[piv], m[col]
        pv = m[col][col]
        for j in range(col, n + 1):
            m[col][j] /= pv
        for r in range(n):
            if r == col:
                continue
            f = m[r][col]
            if abs(f) < 1e-15:
                continue
            for j in range(col, n + 1):
                m[r][j] -= f * m[col][j]
    return [m[i][n] for i in range(n)]


def _least_squares(rows: list[list[float]], rhs: list[float], k: int) -> list[float] | None:
    """Resuelve min ||R·x - y|| con ecuaciones normales (k incógnitas)."""
    ata = [[0.0] * k for _ in range(k)]
    aty = [0.0] * k
    for row, y in zip(rows, rhs):
        for i in range(k):
            aty[i] += row[i] * y
            for j in range(k):
                ata[i][j] += row[i] * row[j]
    # Regularización mínima para estabilidad numérica.
    for i in range(k):
        ata[i][i] += 1e-9
    return solve_linear(ata, aty)


# --------------------------------------------------------------------------
# Afinidad plano_px -> (x,z)
# --------------------------------------------------------------------------

def fit_plan_affine(pairs: list[dict]) -> dict[str, float]:
    """Ajusta plano(px) -> mundo(x,z) con afinidad completa.

    Modelo:  x = a*px + b*py + c ;  z = d*px + e*py + f.
    `pairs`: [{px:[x,y], world:[x,z]}, ...]. Necesita >=3 para afinidad
    completa; con menos degrada a escala+traslación o identidad.
    """
    af = {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0, "f": 0.0}
    pts = []
    for p in pairs:
        px = p.get("px") or []
        wd = p.get("world") or []
        if len(px) >= 2 and len(wd) >= 2:
            pts.append((_num(px[0]), _num(px[1]), _num(wd[0]), _num(wd[1])))
    if not pts:
        return af
    if len(pts) >= 3:
        rows, rhx, rhz = [], [], []
        for x, y, wx, wz in pts:
            rows.append([x, y, 1.0])
            rhx.append(wx)
            rhz.append(wz)
        sx = _least_squares(rows, rhx, 3)
        sz = _least_squares(rows, rhz, 3)
        if sx and sz:
            af = {"a": sx[0], "b": sx[1], "c": sx[2], "d": sz[0], "e": sz[1], "f": sz[2]}
            # Descarta afinidades degeneradas (croquis mal escalado).
            det = af["a"] * af["e"] - af["b"] * af["d"]
            if not math.isfinite(det) or abs(det) < 1e-6:
                return {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0, "f": 0.0}
            return af
    # 1-2 puntos: escala isotrópica + traslación (fallback).
    n = float(len(pts))
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    mwx = sum(p[2] for p in pts) / n
    mwz = sum(p[3] for p in pts) / n
    s = 1.0
    if len(pts) == 2:
        dx = pts[1][0] - pts[0][0]
        dy = pts[1][1] - pts[0][1]
        dwx = pts[1][2] - pts[0][2]
        dwz = pts[1][3] - pts[0][3]
        dpx = math.hypot(dx, dy)
        dw = math.hypot(dwx, dwz)
        if dpx > 1e-6 and dw > 1e-6 and 0.0005 < dw / dpx < 5.0:
            s = dw / dpx
    af = {"a": s, "b": 0.0, "c": mwx - s * mx, "d": 0.0, "e": s, "f": mwz - s * my}
    return af


def apply_plan_affine(af: dict[str, float], px: float, py: float) -> tuple[float, float]:
    return (
        af.get("a", 1.0) * px + af.get("b", 0.0) * py + af.get("c", 0.0),
        af.get("d", 0.0) * px + af.get("e", 1.0) * py + af.get("f", 0.0),
    )


def canvas_to_plan_scale(plano2d: dict | None) -> tuple[float, float]:
    """Factor para pasar del lienzo 750×562 a la resolución real del croquis."""
    if not isinstance(plano2d, dict):
        return (1.0, 1.0)
    ancho = _num(plano2d.get("ancho"), 0.0)
    alto = _num(plano2d.get("alto"), 0.0)
    sx = (ancho / CANVAS_W) if ancho > 1 else 1.0
    sy = (alto / CANVAS_H) if alto > 1 else 1.0
    return (sx, sy)


# --------------------------------------------------------------------------
# Pose de cámara
# --------------------------------------------------------------------------

def cam_mount_height(cam: dict, cota: float) -> float:
    """Altura mundial del objetivo: suelo de la planta + montaje."""
    return cota + max(0.3, _num(cam.get("alto"), 2.4))


def estimate_pitch(cam: dict, cota: float) -> float:
    """Inclinación por defecto: apuntar al suelo a la distancia `alcance`."""
    mount = cam_mount_height(cam, cota)
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))
    dy = max(0.01, mount - cota)
    return math.degrees(math.atan2(dy, alcance))


def fov_vertical(fov_h: float, canvas: tuple[float, float] = (CANVAS_W, CANVAS_H)) -> float:
    """FOV vertical para un lienzo/aspecto dados (compatibilidad con la v2)."""
    return lente.fov_vertical(fov_h, lente.aspecto_de(canvas))


def aspecto_de_camara(cam: dict | None, canvas: tuple[float, float]) -> float:
    """Aspecto del fotograma real de la cámara (o del lienzo si no se conoce)."""
    cam = cam or {}
    asp = _num(cam.get("aspecto"), 0.0)
    if asp > 0.05:
        return asp
    return lente.aspecto_de(canvas)


def _cam_dir(yaw_deg: float, az: float, el: float) -> tuple[float, float, float]:
    yaw = math.radians(yaw_deg)
    forward = (math.cos(yaw), 0.0, math.sin(yaw))
    right = (-math.sin(yaw), 0.0, math.cos(yaw))
    up = (0.0, 1.0, 0.0)
    ce, se, ca, sa = math.cos(el), math.sin(el), math.cos(az), math.sin(az)
    d = [forward[i] * ce * ca + right[i] * ce * sa + up[i] * se for i in range(3)]
    n = math.sqrt(sum(c * c for c in d)) or 1.0
    return (d[0] / n, d[1] / n, d[2] / n)


def pixel_to_floor(
    cam: dict,
    px_x: float,
    px_y: float,
    pitch_deg: float,
    fov_h: float,
    fov_v: float,
    cota: float,
    canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
) -> tuple[float, float, float]:
    """Proyecta un píxel del lienzo al punto del suelo que ve la cámara.

    Devuelve (x, z, confianza). El origen del rayo está a `cota + alto`.

    El píxel se normaliza por el lienzo del trazador y se convierte a ángulos
    con el modelo de lente de la cámara (`plano3d_lente`). Si `fov_v` viene
    informado se usa como escala vertical explícita (comportamiento histórico);
    si no, se deriva del FOV horizontal y del aspecto real del fotograma.
    """
    W, H = canvas
    ox = _num(cam.get("x"))
    oz = _num(cam.get("z"))
    oy = cam_mount_height(cam, cota)
    yaw = _num(cam.get("rumbo"))
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))

    u = _num(px_x) / max(1.0, W)
    v = _num(px_y) / max(1.0, H)

    aspecto = _aspecto_para_rayo(cam, fov_h, fov_v, canvas)
    tipo = lente.normaliza_lente(cam.get("lente"))
    k1 = _num(cam.get("k1"))
    k2 = _num(cam.get("k2"))

    az, el_rel = lente.pixel_a_angulos(u, v, fov_h, aspecto, tipo, k1, k2)
    el = -math.radians(pitch_deg) + el_rel

    dx, dy, dz = _cam_dir(yaw, az, el)

    if abs(dy) > 1e-6:
        t = (cota - oy) / dy
        if t > 0.1 and t < alcance * 5.0 + 8.0:
            return (ox + dx * t, oz + dz * t, 0.7)
    # Sin corte válido: recorte horizontal al alcance, baja confianza.
    horiz = math.hypot(dx, dz)
    if horiz < 1e-6:
        return (ox, oz, 0.15)
    return (ox + (dx / horiz) * alcance, oz + (dz / horiz) * alcance, 0.25)


def _aspecto_para_rayo(cam: dict, fov_h: float, fov_v: float,
                       canvas: tuple[float, float]) -> float:
    """Aspecto coherente con `fov_h`/`fov_v` (o con el fotograma real)."""
    if fov_v and _num(fov_v) > 5.0:
        th = math.tan(math.radians(max(10.0, min(170.0, _num(fov_h, 68.0)))) / 2.0)
        tv = math.tan(math.radians(max(10.0, min(170.0, _num(fov_v)))) / 2.0)
        if tv > 1e-6:
            return th / tv
    return aspecto_de_camara(cam, canvas)


# --------------------------------------------------------------------------
# Homografía suelo<->imagen (calibración asistida)
# --------------------------------------------------------------------------

def calibrar_homografia(puntos: list[dict]) -> dict | None:
    """Ajusta homografía mundo(x,z) -> imagen(canvas 750×562).

    `puntos`: [{img:[u,v], world:[x,z]}, ...] con >=4. Devuelve
    {"h": [9 valores mundo->img], "hi": [9 invertida], "error": rms_px}.
    """
    rows, rhs = [], []
    pts = []
    for p in puntos or []:
        img = p.get("img") or []
        wd = p.get("world") or []
        if len(img) < 2 or len(wd) < 2:
            continue
        X, Z = _num(wd[0]), _num(wd[1])
        u, v = _num(img[0]), _num(img[1])
        rows.append([X, Z, 1, 0, 0, 0, -u * X, -u * Z])
        rhs.append(u)
        rows.append([0, 0, 0, X, Z, 1, -v * X, -v * Z])
        rhs.append(v)
        pts.append((X, Z, u, v))
    if len(pts) < 4:
        return None
    h = _least_squares(rows, rhs, 8)
    if h is None:
        return None
    h9 = h + [1.0]
    hi = invert3(h9)
    if hi is None:
        return None
    # Error de reproyección en píxeles.
    err = 0.0
    for X, Z, u, v in pts:
        pu, pv = apply_homography(h9, X, Z)
        err += (pu - u) ** 2 + (pv - v) ** 2
    rms = math.sqrt(err / max(1, len(pts)))
    return {"h": h9, "hi": hi, "error": round(rms, 3), "n": len(pts)}


def apply_homography(h9: list[float], x: float, y: float) -> tuple[float, float]:
    w = h9[6] * x + h9[7] * y + h9[8]
    if abs(w) < 1e-12:
        w = 1e-12
    return ((h9[0] * x + h9[1] * y + h9[2]) / w, (h9[3] * x + h9[4] * y + h9[5]) / w)


def invert3(m: list[float]) -> list[float] | None:
    a, b, c, d, e, f, g, h, i = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        return None
    inv = [
        (e * i - f * h), -(b * i - c * h), (b * f - c * e),
        -(d * i - f * g), (a * i - c * g), -(a * f - c * d),
        (d * h - e * g), -(a * h - b * g), (a * e - b * d),
    ]
    return [v / det for v in inv]


def imagen_a_suelo(hi: list[float], u: float, v: float) -> tuple[float, float] | None:
    """Punto (x,z) del suelo para un píxel de la imagen (lienzo 750×562)."""
    w = hi[6] * u + hi[7] * v + hi[8]
    if abs(w) < 1e-12:
        return None
    x = (hi[0] * u + hi[1] * v + hi[2]) / w
    z = (hi[3] * u + hi[4] * v + hi[5]) / w
    if not (math.isfinite(x) and math.isfinite(z)):
        return None
    return (x, z)


# --------------------------------------------------------------------------
# Recorte a la planta (contorno + huecos)
# --------------------------------------------------------------------------

def punto_en_poligono(x: float, z: float, poly: list[list[float]]) -> bool:
    if len(poly) < 3:
        return True
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, zi = _num(poly[i][0]), _num(poly[i][1])
        xj, zj = _num(poly[j][0]), _num(poly[j][1])
        if ((zi > z) != (zj > z)) and (x < (xj - xi) * (z - zi) / ((zj - zi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def recortar_a_planta(puntos: list[list[float]], contorno: list[list[float]],
                      huecos: list[list[list[float]]]) -> list[list[float]]:
    """Filtra puntos fuera del contorno o dentro de un hueco sin suelo."""
    if not contorno:
        return puntos
    out = []
    for p in puntos:
        x, z = _num(p[0]), _num(p[1])
        if not punto_en_poligono(x, z, contorno):
            continue
        if any(punto_en_poligono(x, z, h) for h in huecos or []):
            continue
        out.append([round(x, 3), round(z, 3)])
    return out


# --------------------------------------------------------------------------
# Encaje a la geometría del local (muros, puertas, contorno)
# --------------------------------------------------------------------------

SNAP_TOL_DEFECTO = 0.35     # metros
SNAP_ANGULO_DEFECTO = 8.0   # grados
SNAP_LARGO_MIN = 0.20       # metros
DP_EPS = 0.05


def segmentos_de_planta(planta: dict | None) -> list[dict]:
    """Segmentos «encajables» de una planta: muros, vanos de puerta y contorno."""
    planta = planta or {}
    segs: list[dict] = []
    for m in planta.get("muros") or []:
        segs.append({
            "ax": _num(m.get("x1")), "az": _num(m.get("z1")),
            "bx": _num(m.get("x2")), "bz": _num(m.get("z2")),
            "tipo": "muro", "peso": 1.0,
        })
    for p in planta.get("puertas") or []:
        x, z = _num(p.get("x")), _num(p.get("z"))
        ancho = max(0.4, _num(p.get("ancho"), 0.9))
        if str(p.get("eje") or "x").lower() == "z":
            a, b = (x, z - ancho / 2.0), (x, z + ancho / 2.0)
        else:
            a, b = (x - ancho / 2.0, z), (x + ancho / 2.0, z)
        segs.append({"ax": a[0], "az": a[1], "bx": b[0], "bz": b[1],
                     "tipo": "puerta", "peso": 1.2})
    contorno = planta.get("contorno") or []
    for i in range(len(contorno)):
        j = (i + 1) % len(contorno)
        if i == 0 and j == 0:
            continue
        segs.append({
            "ax": _num(contorno[i][0]), "az": _num(contorno[i][1]),
            "bx": _num(contorno[j][0]), "bz": _num(contorno[j][1]),
            "tipo": "contorno", "peso": 0.9,
        })
    # Descarta segmentos nulos.
    out = []
    for s in segs:
        if math.hypot(s["bx"] - s["ax"], s["bz"] - s["az"]) > 1e-6:
            out.append(s)
    return out


def _proyectar_en_segmento(px: float, pz: float, s: dict) -> dict | None:
    """Punto del segmento más cercano a (px,pz) y su distancia."""
    vx, vz = s["bx"] - s["ax"], s["bz"] - s["az"]
    largo2 = vx * vx + vz * vz
    if largo2 <= 1e-12:
        return None
    t = ((px - s["ax"]) * vx + (pz - s["az"]) * vz) / largo2
    tc = max(0.0, min(1.0, t))
    qx, qz = s["ax"] + vx * tc, s["az"] + vz * tc
    return {"x": qx, "z": qz, "d": math.hypot(px - qx, pz - qz),
            "t": tc, "seg": s}


def _cruce_de_vano(a: list[float], b: list[float], s: dict,
                   tol: float) -> tuple[list[float], list[float]] | None:
    """¿La línea A→B atraviesa el vano `s`? Devuelve los extremos del vano."""
    vx, vz = s["bx"] - s["ax"], s["bz"] - s["az"]
    largo = math.hypot(vx, vz)
    if largo < 1e-6:
        return None
    ux, uz = vx / largo, vz / largo

    def t_y_dist(p: list[float]) -> tuple[float, float]:
        dx, dz = p[0] - s["ax"], p[1] - s["az"]
        t = (dx * ux + dz * uz) / largo
        perp = abs(dx * uz - dz * ux)
        return t, perp

    ta, da = t_y_dist(a)
    tb, db = t_y_dist(b)
    if max(da, db) > max(tol * 1.2, 0.20):
        return None
    tmin, tmax = min(ta, tb), max(ta, tb)
    # Cubre la mayor parte del vano (permite que la línea sobresalga un poco).
    if tmin > 0.10 or tmax < 0.90:
        return None
    extremo_a = [s["ax"], s["az"]]
    extremo_b = [s["bx"], s["bz"]]
    return (extremo_a, extremo_b) if ta <= tb else (extremo_b, extremo_a)


def _encajar_punto(px: float, pz: float, segs: list[dict], tol: float) -> dict | None:
    """Segmento más cercano dentro de `tol`.

    Prioriza el vano de puerta: si una puerta está casi tan cerca como el
    muro (margen `PREF_PUERTA`), se elige la puerta. Así una línea dibujada en
    una puerta se ancla al vano y no a la pared entera.
    """
    PREF_PUERTA = 0.15
    mejor = None
    for s in segs:
        r = _proyectar_en_segmento(px, pz, s)
        if r is None or r["d"] > tol:
            continue
        if mejor is None or r["d"] < mejor["d"]:
            mejor = r
    if mejor is not None and mejor["seg"]["tipo"] != "puerta":
        for s in segs:
            if s["tipo"] != "puerta":
                continue
            r = _proyectar_en_segmento(px, pz, s)
            if r is not None and r["d"] <= mejor["d"] + PREF_PUERTA:
                mejor = r
                break
    if mejor is not None:
        mejor["score"] = mejor["d"] / max(0.2, _num(mejor["seg"].get("peso"), 1.0))
    return mejor


def _simplificar(puntos: list[list[float]], eps: float = DP_EPS) -> list[list[float]]:
    """Douglas–Peucker iterativo para dejar una polilínea limpia."""
    if len(puntos) <= 2:
        return puntos
    keep = [False] * len(puntos)
    keep[0] = keep[-1] = True
    pila = [(0, len(puntos) - 1)]
    while pila:
        i, j = pila.pop()
        ax, az = puntos[i]
        bx, bz = puntos[j]
        vx, vz = bx - ax, bz - az
        n2 = vx * vx + vz * vz
        dmax, idx = -1.0, -1
        for k in range(i + 1, j):
            px, pz = puntos[k]
            if n2 <= 1e-12:
                d = math.hypot(px - ax, pz - az)
            else:
                t = max(0.0, min(1.0, ((px - ax) * vx + (pz - az) * vz) / n2))
                d = math.hypot(px - (ax + vx * t), pz - (az + vz * t))
            if d > dmax:
                dmax, idx = d, k
        if dmax > eps and idx > 0:
            keep[idx] = True
            pila.append((i, idx))
            pila.append((idx, j))
    return [p for p, k in zip(puntos, keep) if k]


def encajar_a_geometria(puntos: list[list[float]], planta: dict | None,
                        tol: float = SNAP_TOL_DEFECTO,
                        ang_max: float = SNAP_ANGULO_DEFECTO) -> tuple[list[list[float]], dict]:
    """Ajusta los extremos de la línea a muros/vanos del local.

    Reglas (de más a menos específica):

    1. Si los DOS extremos caen en el MISMO segmento, la línea se acorta/estira
       sobre ese segmento: queda exactamente en el muro o sobre el vano.
    2. Si caen en dos segmentos distintos, cada extremo se proyecta al suyo.
    3. Si solo cae uno, solo ese se mueve.

    Devuelve (puntos_encajados, info).
    """
    info = {"aplicado": False, "motivo": "sin encaje", "tol": round(tol, 3)}
    if not puntos or len(puntos) < 2:
        return puntos, info
    segs = segmentos_de_planta(planta)
    if not segs:
        info["motivo"] = "la planta no tiene muros ni puertas"
        return puntos, info

    a = [_num(puntos[0][0]), _num(puntos[0][1])]
    b = [_num(puntos[-1][0]), _num(puntos[-1][1])]
    medio = [[_num(p[0]), _num(p[1])] for p in puntos[1:-1]]

    # Regla 0: si la línea atraviesa un vano de puerta (sus dos extremos están
    # cerca de la recta del vano y su proyección cubre el ancho), se ancla al
    # vano completo. Es el encaje más fiable y el que más «orden» aporta.
    for s in segs:
        if s["tipo"] != "puerta":
            continue
        span = _cruce_de_vano(a, b, s, tol)
        if span is not None:
            resultado = [[round(span[0][0], 3), round(span[0][1], 3)]]
            resultado += [[round(p[0], 3), round(p[1], 3)] for p in medio]
            resultado.append([round(span[1][0], 3), round(span[1][1], 3)])
            info.update({"aplicado": True, "motivo": "cubre el vano de la puerta",
                         "segmentos": len(segs), "tipo": "puerta"})
            return _simplificar(resultado), info

    ea = _encajar_punto(a[0], a[1], segs, tol)
    eb = _encajar_punto(b[0], b[1], segs, tol)

    nuevo_a, nuevo_b = list(a), list(b)
    tipos: list[str] = []

    if ea and eb and ea["seg"] is eb["seg"]:
        seg = ea["seg"]
        largo = math.hypot(seg["bx"] - seg["ax"], seg["bz"] - seg["az"])
        t1, t2 = ea["t"], eb["t"]
        if abs(t1 - t2) * largo < SNAP_LARGO_MIN:
            # Los dos extremos caen casi en el mismo punto del segmento.
            info["motivo"] = "encaje degenerado; se conserva la línea"
            return puntos, info
        p1 = [seg["ax"] + (seg["bx"] - seg["ax"]) * t1,
              seg["az"] + (seg["bz"] - seg["az"]) * t1]
        p2 = [seg["ax"] + (seg["bx"] - seg["ax"]) * t2,
              seg["az"] + (seg["bz"] - seg["az"]) * t2]
        if seg["tipo"] == "puerta" and min(t1, t2) <= 0.02 and max(t1, t2) >= 0.98:
            # La línea cubre el vano de puerta completo: encaje perfecto.
            nuevo_a, nuevo_b = [seg["ax"], seg["az"]], [seg["bx"], seg["bz"]]
            info["motivo"] = "cubre el vano de la puerta"
        else:
            nuevo_a, nuevo_b = p1, p2
            info["motivo"] = ("alineada sobre la puerta" if seg["tipo"] == "puerta"
                              else "alineada sobre el muro")
        tipos.append(seg["tipo"])
    else:
        if ea:
            nuevo_a = [ea["x"], ea["z"]]
            tipos.append(ea["seg"]["tipo"])
        if eb:
            nuevo_b = [eb["x"], eb["z"]]
            tipos.append(eb["seg"]["tipo"])
        if ea and eb:
            info["motivo"] = "extremos encajados en muros"
        elif ea or eb:
            info["motivo"] = "un extremo encajado"

    if not tipos:
        return puntos, info

    # Alineación angular: si los segmentos de apoyo son casi paralelos entre sí
    # y a la línea, se gira esta hasta la dirección media (evita el «casi sí»).
    if ea and eb and ea["seg"] is not eb["seg"]:
        d1 = math.atan2(ea["seg"]["bz"] - ea["seg"]["az"], ea["seg"]["bx"] - ea["seg"]["ax"])
        d2 = math.atan2(eb["seg"]["bz"] - eb["seg"]["az"], eb["seg"]["bx"] - eb["seg"]["ax"])
        diff = abs(((d1 - d2 + math.pi / 2) % math.pi) - math.pi / 2)
        ang = math.atan2(nuevo_b[1] - nuevo_a[1], nuevo_b[0] - nuevo_a[0])
        desvio = ((ang - (d1 + d2) / 2.0 + math.pi / 2) % math.pi) - math.pi / 2
        if math.degrees(diff) <= ang_max and abs(math.degrees(desvio)) <= ang_max:
            ref = (d1 + d2) / 2.0
            largo = math.hypot(nuevo_b[0] - nuevo_a[0], nuevo_b[1] - nuevo_a[1])
            cx = (nuevo_a[0] + nuevo_b[0]) / 2.0
            cz = (nuevo_a[1] + nuevo_b[1]) / 2.0
            ux, uz = math.cos(ref), math.sin(ref)
            signo = 1.0 if math.cos(ang - ref) >= 0 else -1.0
            nuevo_a = [cx - signo * ux * largo / 2.0, cz - signo * uz * largo / 2.0]
            nuevo_b = [cx + signo * ux * largo / 2.0, cz + signo * uz * largo / 2.0]
            info["motivo"] += " y alineada"

    if math.hypot(nuevo_b[0] - nuevo_a[0], nuevo_b[1] - nuevo_a[1]) < SNAP_LARGO_MIN:
        info["motivo"] = "encaje degenerado; se conserva la línea"
        return puntos, info

    resultado = [[round(nuevo_a[0], 3), round(nuevo_a[1], 3)]]
    for p in medio:
        resultado.append([round(p[0], 3), round(p[1], 3)])
    resultado.append([round(nuevo_b[0], 3), round(nuevo_b[1], 3)])
    resultado = _simplificar(resultado)
    info["aplicado"] = True
    info["segmentos"] = len(segs)
    return resultado, info



# --------------------------------------------------------------------------
# Calibración manual contra la maqueta 3D (pares imagen <-> mundo)
# --------------------------------------------------------------------------

def _hull_area(pts: list[tuple[float, float]]) -> float:
    """Área del cierre convexo (monotone chain). 0 si hay <3 puntos."""
    ps = sorted(set((round(p[0], 6), round(p[1], 6)) for p in pts))
    if len(ps) < 3:
        return 0.0

    def cruce(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    inferior = []
    for p in ps:
        while len(inferior) >= 2 and cruce(inferior[-2], inferior[-1], p) <= 0:
            inferior.pop()
        inferior.append(p)
    superior = []
    for p in reversed(ps):
        while len(superior) >= 2 and cruce(superior[-2], superior[-1], p) <= 0:
            superior.pop()
        superior.append(p)
    casco = inferior[:-1] + superior[:-1]
    area = 0.0
    for i in range(len(casco)):
        j = (i + 1) % len(casco)
        area += casco[i][0] * casco[j][1] - casco[j][0] * casco[i][1]
    return abs(area) / 2.0


def _residuos_pares(h9: list[float], puntos: list[dict]) -> list[float]:
    out = []
    for p in puntos:
        img = p.get("img") or [0, 0]
        wd = p.get("world") or [0, 0]
        pu, pv = apply_homography(h9, _num(wd[0]), _num(wd[1]))
        out.append(round(math.hypot(pu - _num(img[0]), pv - _num(img[1])), 2))
    return out


def vista_previa_calibracion(puntos: list[dict], lineas: list[dict] | None = None,
                             canvas: tuple[float, float] = (CANVAS_W, CANVAS_H)) -> dict:
    """Homografía provisional con pares imagen<->mundo y control de calidad.

    No guarda nada: la usa el panel para enseñar residuos, advertir de puntos
    mal repartidos y dibujar las líneas de esa cámara ya reproyectadas.
    """
    puntos = [p for p in (puntos or []) if isinstance(p, dict)]
    validos = []
    for p in puntos:
        img = p.get("img") or []
        wd = p.get("world") or []
        if len(img) >= 2 and len(wd) >= 2:
            validos.append(p)
    if len(validos) < 4:
        return {"ok": False, "error": "Se necesitan al menos 4 pares de puntos.",
                "n": len(validos), "residuos": [], "advertencias": [
                    "Faltan pares: con menos de 4 no se puede calibrar."]}

    res = calibrar_homografia(validos)
    if res is None:
        return {"ok": False, "error": "No se pudo resolver la homografía (puntos degenerados).",
                "n": len(validos), "residuos": [], "advertencias": [
                    "Los puntos están casi en línea o repetidos."]}
    h9 = res["h"]
    residuos = _residuos_pares(h9, validos)

    # Par que más empeora el ajuste (leave-one-out).
    atipico = None
    mejor_mejora = 0.0
    if len(validos) >= 5:
        base = sum(residuos) / len(residuos)
        for i in range(len(validos)):
            resto = validos[:i] + validos[i + 1:]
            r2 = calibrar_homografia(resto)
            if r2 is None:
                continue
            e2 = sum(_residuos_pares(r2["h"], resto)) / len(resto)
            if base - e2 > mejor_mejora:
                mejor_mejora = base - e2
                atipico = i
                if mejor_mejora >= base * 0.5:
                    break

    w, h = canvas
    pts_img = [(_num((p.get("img") or [0, 0])[0]), _num((p.get("img") or [0, 0])[1]))
               for p in validos]
    xs = [p[0] for p in pts_img] or [0.0]
    ys = [p[1] for p in pts_img] or [0.0]
    ancho_rel = (max(xs) - min(xs)) / max(1.0, w)
    alto_rel = (max(ys) - min(ys)) / max(1.0, h)
    area_rel = _hull_area(pts_img) / max(1.0, w * h)

    advertencias = []
    if ancho_rel < 0.15 or alto_rel < 0.15:
        advertencias.append(
            "Los puntos están agrupados: repártelos por buena parte del encuadre "
            "o la calibración solo será fiable en esa zona.")
    if area_rel < 0.04:
        advertencias.append(
            "Los puntos ocupan muy poca superficie de la imagen (área "
            f"{round(area_rel * 100, 1)} %); busca esquinas y jambas en extremos opuestos.")
    if res["error"] > 20.0:
        advertencias.append(
            "Error de reproyección alto (" + str(round(res["error"], 1)) + " px): "
            "algún par está mal colocado.")
    if atipico is not None:
        advertencias.append(
            "El par " + str(atipico + 1) + " parece desviado; revísalo.")

    salida_lineas = []
    hi = res["hi"]
    for l in lineas or []:
        if not isinstance(l, dict):
            continue
        a = imagen_a_suelo(hi, _num(l.get("img_x1")), _num(l.get("img_y1")))
        b = imagen_a_suelo(hi, _num(l.get("img_x2")), _num(l.get("img_y2")))
        if a and b:
            salida_lineas.append({"linea_id": int(l.get("linea_id") or 0),
                                  "a": [round(a[0], 3), round(a[1], 3)],
                                  "b": [round(b[0], 3), round(b[1], 3)]})
    return {
        "ok": True,
        "error_px": round(res["error"], 2),
        "residuos": residuos,
        "atipico": atipico,
        "n": len(validos),
        "advertencias": advertencias,
        "dispersion": {"ancho": round(ancho_rel, 3), "alto": round(alto_rel, 3),
                       "area": round(area_rel, 3)},
        "h": h9,
        "lineas": salida_lineas,
    }


# --------------------------------------------------------------------------
# Propuesta de línea
# --------------------------------------------------------------------------

def _planta_de(cam: dict | None, plantas: list[dict]) -> dict:
    pid = int((cam or {}).get("planta_id") or 0)
    for pl in plantas or []:
        if int(pl.get("id") or 0) == pid:
            return pl
    return (plantas or [{}])[0] if plantas else {}


def _resultado(linea_id: int, puntos: list[list[float]], cota: float, conf: float,
               estado: str, origen: str, planta_id: int, motivo: str,
               alto: float = 2.0) -> dict:
    if len(puntos) < 2:
        return {"linea_id": linea_id, "omitida": True, "motivo": "sin intersección con superficie transitable"}
    a, b = puntos[0], puntos[-1]
    return {
        "linea_id": linea_id,
        "puntos": puntos,
        "ax": a[0], "az": a[1], "bx": b[0], "bz": b[1],
        "cota": round(cota, 3), "alto": round(alto, 3),
        "confianza": round(max(0.0, min(1.0, conf)), 3),
        "estado": estado, "origen": origen, "planta_id": planta_id,
        "algoritmo_version": ALGORITMO_VERSION,
        "motivo": motivo,
    }


def _finalizar(lid: int, raw: list[list[float]], planta: dict, cota: float,
               conf: float, estado: str, origen: str, planta_id: int, motivo: str,
               alto: float = 2.0, snap: dict | None = None) -> dict:
    contorno = (planta or {}).get("contorno") or []
    huecos = (planta or {}).get("huecos") or []
    rec = recortar_a_planta(raw, contorno, huecos)
    if len(rec) < 2:
        # Fuera del contorno: se conserva la propuesta pero marcada para revisar.
        rec = [[round(_num(p[0]), 3), round(_num(p[1]), 3)] for p in raw]
        conf = max(0.15, conf * 0.5)
        estado = "pendiente"
        motivo += " (fuera del contorno; revisar)"

    # Capa C: encaje a muros y vanos de puerta.
    snap = snap or {}
    info_snap: dict = {"aplicado": False, "motivo": "encaje desactivado"}
    originales = None
    if snap.get("activo", True):
        encajados, info_snap = encajar_a_geometria(
            rec, planta,
            _num(snap.get("tol"), SNAP_TOL_DEFECTO),
            _num(snap.get("angulo"), SNAP_ANGULO_DEFECTO),
        )
        if info_snap.get("aplicado"):
            originales = [list(p) for p in rec]
            rec = encajados
            motivo += " · " + str(info_snap.get("motivo") or "encajada")

    res = _resultado(lid, rec, cota, conf, estado, origen, planta_id, motivo, alto)
    if "omitida" in res:
        return res
    res["snap"] = info_snap
    if originales:
        res["puntos_originales"] = originales
    return res


def proponer_linea(linea: dict, cam: dict | None, calib: dict | None, cota: float,
                   plan_affine: dict | None, planta: dict, plano2d: dict | None,
                   canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
                   snap: dict | None = None) -> dict:
    lid = int(linea.get("linea_id") or 0)
    planta_id = int((cam or {}).get("planta_id") or planta.get("id") or 0)

    def cerrar(puntos, conf, estado, origen, motivo):
        return _finalizar(lid, puntos, planta, cota, conf, estado, origen,
                          planta_id, motivo, snap=snap)

    # 1) Homografía de cámara (si está calibrada): imagen -> suelo, lo más fiable.
    calib = calib or {}
    hi = calib.get("homografia_inv") if isinstance(calib.get("homografia_inv"), list) else None
    if isinstance(calib.get("homografia"), (str, list)):
        h = calib.get("homografia")
        if isinstance(h, str):
            try:
                h = json.loads(h)
            except json.JSONDecodeError:
                h = None
        if isinstance(h, list) and len(h) >= 9:
            hi = invert3([_num(v) for v in h[:9]])

    if hi:
        a = imagen_a_suelo(hi, _num(linea.get("img_x1")), _num(linea.get("img_y1")))
        b = imagen_a_suelo(hi, _num(linea.get("img_x2")), _num(linea.get("img_y2")))
        if a and b:
            return cerrar([list(a), list(b)], 0.9, "verificada", "calibrada",
                          "homografía de cámara")

    def proyectar_por_camara(pose_auto: bool):
        """Proyecta los dos extremos con la pose de la cámara (lente incluida)."""
        cam_eff = dict(cam or {})
        for k in ("lente", "k1", "k2", "aspecto"):
            v = calib.get(k)
            if v not in (None, ""):
                cam_eff[k] = v
        if pose_auto:
            for k in ("cam_x", "cam_z", "cam_alto"):
                if calib.get(k) not in (None, ""):
                    cam_eff[{"cam_x": "x", "cam_z": "z", "cam_alto": "alto"}[k]] = _num(calib.get(k))
            if calib.get("rumbo") not in (None, ""):
                cam_eff["rumbo"] = _num(calib.get("rumbo"))
        fov_h = _num(calib.get("fov_h"), _num((cam or {}).get("fov"), 68.0))
        fov_v = _num(calib.get("fov_v"), 0.0)
        if fov_v <= 5.0:
            fov_v = lente.fov_vertical(fov_h, aspecto_de_camara(cam_eff, canvas))
        pitch = _num(calib.get("pitch") if pose_auto or calib.get("pitch") else None,
                     estimate_pitch(cam_eff, cota))
        if calib.get("roll") not in (None, ""):
            cam_eff["roll"] = _num(calib.get("roll"))
        a = pixel_to_floor(cam_eff, _num(linea.get("img_x1")), _num(linea.get("img_y1")),
                           pitch, fov_h, fov_v, cota, canvas)
        b = pixel_to_floor(cam_eff, _num(linea.get("img_x2")), _num(linea.get("img_y2")),
                           pitch, fov_h, fov_v, cota, canvas)
        return cam_eff, a, b

    # 2) Pose autoubicada (autocalibración aplicada): manda sobre el croquis.
    if cam and str(calib.get("pose_auto") or "") not in ("", "0", "False", "false"):
        cam_eff, a, b = proyectar_por_camara(True)
        motivo = "pose autoubicada contra el directo"
        tipo_lente = lente.normaliza_lente(cam_eff.get("lente"))
        if tipo_lente != "rectilinea":
            motivo += f" (lente {tipo_lente})"
        return cerrar([[a[0], a[1]], [b[0], b[1]]], max(0.6, min(a[2], b[2])),
                      "sin_verificar", "auto", motivo)

    # 3) Ancla del plano 2D (escala lienzo->croquis + afinidad).
    tiene_plano = all(linea.get(k) is not None for k in
                      ("plano_x1", "plano_y1", "plano_x2", "plano_y2")) \
        and str(linea.get("plano_id") or "") != ""
    if tiene_plano:
        af = plan_affine or {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0, "f": 0.0}
        sx, sy = canvas_to_plan_scale(plano2d)
        ax, az = apply_plan_affine(af, _num(linea.get("plano_x1")) * sx, _num(linea.get("plano_y1")) * sy)
        bx, bz = apply_plan_affine(af, _num(linea.get("plano_x2")) * sx, _num(linea.get("plano_y2")) * sy)
        return cerrar([[ax, az], [bx, bz]], 0.8, "sin_verificar", "plano2d",
                      "anclada al plano 2D (escala corregida)")

    # 4) Proyección por cámara con la pose declarada en la maqueta.
    if not cam:
        return {"linea_id": lid, "omitida": True, "motivo": "cámara sin posición en la maqueta"}

    cam_eff, a, b = proyectar_por_camara(False)
    conf = max(0.15, min(a[2], b[2]))
    estado = "pendiente" if conf < 0.6 else "sin_verificar"
    motivo = "proyección geométrica por cámara"
    tipo_lente = lente.normaliza_lente(cam_eff.get("lente"))
    if tipo_lente != "rectilinea":
        motivo += f" (lente {tipo_lente})"
    return cerrar([[a[0], a[1]], [b[0], b[1]]], conf, estado, "auto", motivo)


def _camara_de(linea: dict, camaras: dict) -> dict | None:
    cid = str(linea.get("camara_id") or "")
    cam = camaras.get(cid) or camaras.get(int(cid) if cid.isdigit() else cid)
    return cam if isinstance(cam, dict) else None


def procesar(payload: dict) -> dict:
    """CLI: propone todas las líneas de un local."""
    maqueta = payload.get("maqueta") or {}
    camaras = payload.get("camaras") or {}
    calib = payload.get("calib") or {}
    lineas = payload.get("lineas") or []
    plantas = maqueta.get("plantas") or []
    plano2d = maqueta.get("plano2d") or {}
    snap = payload.get("snap") if isinstance(payload.get("snap"), dict) else {}

    pairs = []
    for cid, cam in camaras.items():
        if not isinstance(cam, dict):
            continue
        px = cam.get("plano_px")
        if isinstance(px, list) and len(px) >= 2:
            pairs.append({"px": [_num(px[0]), _num(px[1])],
                          "world": [_num(cam.get("x")), _num(cam.get("z"))]})
    plan_affine = fit_plan_affine(pairs)

    out = []
    for linea in lineas:
        cam = _camara_de(linea, camaras)
        cid = str(linea.get("camara_id") or "")
        cal = calib.get(cid) or calib.get(int(cid) if cid.isdigit() else cid) or {}
        planta = _planta_de(cam, plantas)
        cota = _num(planta.get("cota"), 0.0)
        out.append(proponer_linea(linea, cam, cal, cota, plan_affine, planta, plano2d,
                                  snap=snap))
    return {"lineas": out, "plan_affine": plan_affine, "algoritmo_version": ALGORITMO_VERSION}


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": f"JSON de entrada inválido: {exc}"}))
        return 2
    if not isinstance(payload, dict):
        print(json.dumps({"ok": False, "error": "se esperaba un objeto JSON"}))
        return 2
    try:
        if payload.get("accion") == "calibrar_vista_previa":
            res = vista_previa_calibracion(
                payload.get("puntos") or [],
                payload.get("lineas") or [],
                (CANVAS_W, CANVAS_H),
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 4
        if payload.get("accion") == "calibrar":
            puntos = payload.get("puntos") or []
            # Si los pares vienen del croquis 2D, se convierten a metros.
            if any(isinstance(p, dict) and p.get("plano") for p in puntos):
                maqueta = payload.get("maqueta") or {}
                camaras = payload.get("camaras") or {}
                pairs = []
                for cid, cam in camaras.items():
                    if not isinstance(cam, dict):
                        continue
                    px = cam.get("plano_px")
                    if isinstance(px, list) and len(px) >= 2:
                        pairs.append({"px": [_num(px[0]), _num(px[1])],
                                      "world": [_num(cam.get("x")), _num(cam.get("z"))]})
                af = fit_plan_affine(pairs)
                for p in puntos:
                    if isinstance(p, dict) and p.get("plano"):
                        pl = p.get("plano")
                        if isinstance(pl, list) and len(pl) >= 2:
                            x, z = apply_plan_affine(af, _num(pl[0]), _num(pl[1]))
                            p["world"] = [x, z]
            res = calibrar_homografia(puntos)
            if res is None:
                print(json.dumps({"ok": False, "error": "se necesitan al menos 4 correspondencias válidas"}))
                return 4
            res["ok"] = True
            print(json.dumps(res))
            return 0
        res = procesar(payload)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3
    res["ok"] = True
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
