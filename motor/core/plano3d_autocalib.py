"""Autoubicación de una cámara del plano 3D contra su directo.

Idea: la maqueta ya sabe dónde están los muros, las puertas y el mobiliario.
Se supone una pose inicial (la declarada en la maqueta), se proyecta la maqueta
como alambre sobre el fotograma real y se busca la pose que mejor encaja con
los bordes de la imagen. Nada de «buscar la línea»: lo que se ajusta es la
CÁMARA, y con ella se recolocan todas sus líneas.

Pipeline:

1. `preparar_mapa()`: bordes reales (Canny), transformada de distancia y
   orientación del gradiente, para medir cuánto se parece el alambre.
2. Semilla: puntos de fuga de los segmentos detectados (LSD/Hough) para
   estimar `pitch`/`roll`, y el `rumbo` declarado para el azimut.
3. Búsqueda: rejilla gruesa (rumbo, pitch, fov) + Nelder-Mead sobre
   (rumbo, pitch, roll, fov, dx, dz, daltura) con regularización al prior.
4. Detección de lente: se comparan rectilínea, gran angular y ojo de pez.
5. Métricas honestas: residuo medio (px), cobertura, ambigüedad y confianza.
   Con poca señal se devuelve confianza baja, nunca una pose inventada.

OpenCV es opcional: sin él, `autocalibrar()` devuelve `sin_opencv`.
"""

from __future__ import annotations

import json
import math
import os
import sys
from typing import Any, Callable

try:  # paquete (tests)
    from . import plano3d_lente as lente
    from . import plano3d_pose as pose
    from . import plano3d_wireframe as wire
except ImportError:  # CLI
    import plano3d_lente as lente  # type: ignore
    import plano3d_pose as pose  # type: ignore
    import plano3d_wireframe as wire  # type: ignore

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
except Exception:  # noqa: BLE001
    cv2 = None  # type: ignore
    np = None  # type: ignore

ALGORITMO_VERSION = 1

# --- Límites y tolerancias (documentados y ajustables) --------------------
PRIOR = {
    "rumbo": 25.0,     # grados
    "pitch": 15.0,
    "roll": 5.0,
    "fov_rel": 0.18,   # fracción del FOV declarado
    "pos_m": 0.60,     # metros (x y z)
    "alto_m": 0.35,
}
ANCHO_TRABAJO = 640          # lado máximo de la imagen de trabajo
DIST_MAX_PX = 24.0           # recorte de la distancia en el coste (robustez)
COBERTURA_PX = 3.0           # umbral para contar «borde con soporte»
MAX_FRAMES = 3
MIN_PUNTOS = 40              # por debajo, la imagen no aporta señal


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def pose_inicial(cam: dict, cota: float) -> dict:
    """Pose de partida a partir de la cámara de la maqueta / calibración."""
    fov = max(20.0, min(160.0, _num(cam.get("fov"), 68.0)))
    return {
        "x": _num(cam.get("x")),
        "z": _num(cam.get("z")),
        "alto": max(0.3, _num(cam.get("alto"), 2.4)),
        "rumbo": _num(cam.get("rumbo")),
        "pitch": _num(cam.get("pitch")) if cam.get("pitch") not in (None, "") else _pitch_estimado(cam, cota),
        "roll": _num(cam.get("roll")),
        "fov": fov,
        "lente": lente.normaliza_lente(cam.get("lente")),
        "k1": _num(cam.get("k1")),
        "k2": _num(cam.get("k2")),
    }


def _pitch_estimado(cam: dict, cota: float) -> float:
    mount = max(0.3, _num(cam.get("alto"), 2.4))
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))
    return math.degrees(math.atan2(mount, alcance))


def cam_de_pose(p: dict, aspecto: float) -> dict:
    """Diccionario de cámara que consume `plano3d_pose`."""
    return {
        "x": _num(p.get("x")), "z": _num(p.get("z")),
        "alto": _num(p.get("alto"), 2.4),
        "rumbo": _num(p.get("rumbo")), "pitch": _num(p.get("pitch")),
        "roll": _num(p.get("roll")),
        "fov": _num(p.get("fov"), 68.0),
        "lente": lente.normaliza_lente(p.get("lente")),
        "k1": _num(p.get("k1")), "k2": _num(p.get("k2")),
        "aspecto": max(0.05, _num(aspecto, 1.3333)),
    }


# --------------------------------------------------------------------------
# Mapa de bordes del fotograma real
# --------------------------------------------------------------------------

def _leer_gris(ruta: str):
    img = cv2.imread(ruta, cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None
    h, w = img.shape[:2]
    if w > ANCHO_TRABAJO:
        f = ANCHO_TRABAJO / float(w)
        img = cv2.resize(img, (ANCHO_TRABAJO, max(1, int(h * f))), interpolation=cv2.INTER_AREA)
    return img


def preparar_mapa(ruta: str) -> dict | None:
    """Bordes + distancia + orientación del gradiente de un fotograma."""
    gris = _leer_gris(ruta)
    if gris is None:
        return None
    # Mediana (mata el ruido de sensor) + gaussiano (suaviza el borde).
    gris = cv2.medianBlur(gris, 3)
    gris = cv2.GaussianBlur(gris, (5, 5), 0)
    # Canny con umbrales automáticos a partir de la energía del gradiente:
    # así una imagen con poco contraste no se llena de bordes falsos.
    sobel = cv2.Sobel(gris, cv2.CV_32F, 1, 0, ksize=3) ** 2 + \
        cv2.Sobel(gris, cv2.CV_32F, 0, 1, ksize=3) ** 2
    ref = float(np.percentile(np.sqrt(sobel), 99.0))
    low = int(max(20.0, min(200.0, ref * 0.35)))
    high = int(max(low + 20, min(255.0, ref * 0.9)))
    bordes = cv2.Canny(gris, low, high)
    bordes = cv2.dilate(bordes, np.ones((3, 3), np.uint8), iterations=1)
    inv = cv2.bitwise_not(bordes)
    dist = cv2.distanceTransform(inv, cv2.DIST_L2, 3)
    gx = cv2.Sobel(gris, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gris, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    ang = (np.arctan2(gy, gx) + math.pi) % math.pi   # orientación de la arista
    h, w = gris.shape[:2]
    return {"dist": dist, "ang": ang, "mag": mag, "tam": (float(w), float(h))}


# --------------------------------------------------------------------------
# Coste: cuánto se parece el alambre a los bordes reales
# --------------------------------------------------------------------------

def preparar_geometria(planta: dict, paso_m: float = 0.35) -> dict:
    """Puntos 3D del alambre en arrays numpy (una vez por planta)."""
    m = wire.muestras_3d(planta, paso_m)
    P = np.array([x["p"] for x in m], dtype="float64")
    D = np.array([x["dir"] for x in m], dtype="float64")
    W_ = np.array([x["peso"] for x in m], dtype="float64")
    return {"P": P, "D": D, "peso": W_, "n": len(m)}


def proyectar_np(geo: dict, cam: dict, cota: float, tam: tuple[float, float]) -> dict:
    """Proyecta el alambre a píxeles (vectorizado) para lentes no ojo de pez.

    Devuelve `u`, `v` (arrays) y la máscara de puntos válidos. La fórmula es
    exactamente la de `plano3d_pose.pixel_de_punto`, pero sin bucle.
    """
    w, h = tam
    ox, oy, oz = pose.origen_de(cam, cota)
    P = geo["P"]
    dx = P[:, 0] - ox
    dy = P[:, 1] - oy
    dz = P[:, 2] - oz
    n = np.sqrt(dx * dx + dy * dy + dz * dz)
    n[n < 1e-6] = 1e-6
    yaw = math.radians(_num(cam.get("rumbo")))
    cy, sy = math.cos(yaw), math.sin(yaw)
    fwd = dx * cy + dz * sy
    rgt = -dx * sy + dz * cy
    az = np.arctan2(rgt, fwd)
    el = np.arcsin(np.clip(dy / n, -1.0, 1.0))
    el_rel = el + math.radians(_num(cam.get("pitch")))

    fh = _num(cam.get("fov"), 68.0)
    asp = max(0.05, _num(cam.get("aspecto"), w / h))
    fv = _num(cam.get("fov_v"), 0.0)
    if fv <= 5.0:
        fv = lente.fov_vertical(fh, asp)
    tan_h = math.tan(math.radians(max(10.0, min(179.0, fh))) / 2.0)
    tan_v = math.tan(math.radians(max(10.0, min(179.0, fv))) / 2.0)

    ca = np.cos(az)
    ca[np.abs(ca) < 1e-4] = 1e-4
    x = np.tan(az)
    y = -np.tan(el_rel) / ca      # v crece hacia abajo, el hacia arriba
    k1 = _num(cam.get("k1"))
    k2 = _num(cam.get("k2"))
    if abs(k1) > 1e-9 or abs(k2) > 1e-9:
        r2 = x * x + y * y
        f = 1.0 + k1 * r2 + k2 * r2 * r2
        x = x * f
        y = y * f
    u = 0.5 + x / (2.0 * tan_h)
    v = 0.5 + y / (2.0 * tan_v)

    # Roll: giro isótropo alrededor del centro.
    roll = _num(cam.get("roll"))
    if abs(roll) > 1e-9:
        r = math.radians(-roll)
        xx = (u - 0.5)
        yy = (v - 0.5) / asp
        u = 0.5 + xx * math.cos(r) - yy * math.sin(r)
        v = 0.5 + (xx * math.sin(r) + yy * math.cos(r)) * asp

    px = u * w
    py = v * h
    valido = (fwd > 0.15) & np.isfinite(px) & np.isfinite(py)
    return {"u": px, "v": py, "valido": valido,
            "prof": np.maximum(0.05, n), "az": az, "el": el_rel}


def _proyeccion(geo: dict, planta: dict, cam: dict, cota: float,
                tam: tuple[float, float]) -> dict:
    """Proyección del alambre válida para cualquier lente.

    Para ojo de pez (que no es lineal en el píxel) se usa `plano3d_pose`.
    """
    if lente.normaliza_lente(cam.get("lente")) in ("rectilinea", "gran_angular"):
        return proyectar_np(geo, cam, cota, tam)
    u = np.full(geo["n"], np.nan)
    v = np.full(geo["n"], np.nan)
    prof = np.full(geo["n"], np.nan)
    valido = np.zeros(geo["n"], dtype=bool)
    for i in range(geo["n"]):
        r = pose.pixel_de_punto(cam, tuple(geo["P"][i]), cota, canvas=tam,
                                fov_h=_num(cam.get("fov"), 68.0),
                                lente_nombre=cam.get("lente"), tam=tam)
        if r is not None:
            u[i], v[i], prof[i], valido[i] = r[0], r[1], r[2], True
    return {"u": u, "v": v, "valido": valido, "prof": prof}


def coste(params: dict, planta: dict, cota: float, mapas: list[dict],
          prior: dict, geo: dict | None = None) -> dict:
    """Coste de una pose: residuo (px), cobertura, orientación y regularización.

    Se mide solo en una dirección (alambre -> borde real) con distancia
    truncada: es robusto a la textura de la imagen y a objetos que no están en
    la maqueta (personas, carteles).
    """
    if geo is None:
        geo = preparar_geometria(planta)
    total_w = 0.0
    total_d = 0.0
    total_ori = 0.0
    total_ori_w = 0.0
    cubiertos = 0.0
    n_total = 0
    usados = 0
    peso = geo["peso"]

    for mapa in mapas:
        tam = mapa["tam"]
        cam = cam_de_pose(params, tam[0] / tam[1])
        pr = _proyeccion(geo, planta, cam, cota, tam)
        dist, ang, mag = mapa["dist"], mapa["ang"], mapa["mag"]
        h, w = dist.shape[:2]
        u, v = pr["u"], pr["v"]
        dentro = pr["valido"] & np.isfinite(u) & np.isfinite(v)
        dentro &= (u >= 0) & (v >= 0) & (u < w) & (v < h)
        if not np.any(dentro):
            continue
        usados += 1
        ix = np.clip(np.round(u[dentro]).astype("int32"), 0, w - 1)
        iy = np.clip(np.round(v[dentro]).astype("int32"), 0, h - 1)
        pw = peso[dentro]
        d = dist[iy, ix]
        d = np.minimum(d, DIST_MAX_PX)
        total_w += float(pw.sum())
        total_d += float((pw * d).sum())
        n_total += int(dentro.sum())
        cubiertos += float(pw[d <= COBERTURA_PX].sum())

        # Orientación: compara la dirección del alambre con el gradiente real.
        dirv = geo["D"][dentro]
        P2 = geo["P"][dentro] + dirv * 0.25
        pr2 = _proyeccion({"P": P2, "D": dirv, "peso": pw, "n": len(P2)},
                          planta, cam, cota, tam)
        ok2 = pr2["valido"] & np.isfinite(pr2["u"]) & np.isfinite(pr2["v"])
        if np.any(ok2):
            a2 = np.arctan2(pr2["v"][ok2] - v[dentro][ok2], pr2["u"][ok2] - u[dentro][ok2])
            ga = ang[iy[ok2], ix[ok2]]
            gm = mag[iy[ok2], ix[ok2]]
            dif = np.abs(ga - a2)
            dif = np.minimum(dif, math.pi - dif)
            sel = gm > 12.0
            if np.any(sel):
                ww = pw[ok2][sel]
                total_ori += float((ww * (1.0 - np.cos(2.0 * dif[sel])) / 2.0).sum())
                total_ori_w += float(ww.sum())

    if total_w <= 0 or n_total < MIN_PUNTOS:
        return {"coste": 1e6, "residuo": 99.0, "cobertura": 0.0,
                "orientacion": 1.0, "puntos": n_total, "mapas": usados,
                "regularizacion": 0.0}

    residuo = total_d / total_w
    cobertura = cubiertos / total_w
    orient = (total_ori / total_ori_w) if total_ori_w > 0 else 0.30
    coste_v = residuo * (1.0 + 1.4 * orient) + (1.0 - cobertura) * 6.0

    reg = 0.0
    reg += 0.05 * (_num(params.get("rumbo")) - _num(prior.get("rumbo"))) ** 2 / max(1.0, PRIOR["rumbo"] ** 2)
    reg += 0.05 * (_num(params.get("pitch")) - _num(prior.get("pitch"))) ** 2 / max(1.0, PRIOR["pitch"] ** 2)
    reg += 0.30 * (_num(params.get("roll")) - _num(prior.get("roll"))) ** 2 / max(0.5, PRIOR["roll"] ** 2)
    reg += 0.10 * ((_num(params.get("x")) - _num(prior.get("x"))) ** 2
                   + (_num(params.get("z")) - _num(prior.get("z"))) ** 2) / max(0.08, PRIOR["pos_m"] ** 2)
    reg += 0.10 * (_num(params.get("alto")) - _num(prior.get("alto"))) ** 2 / max(0.05, PRIOR["alto_m"] ** 2)
    fovp = max(1.0, _num(prior.get("fov"), 68.0))
    reg += 0.15 * ((_num(params.get("fov")) - fovp) / (fovp * PRIOR["fov_rel"])) ** 2
    coste_v += reg

    return {"coste": coste_v, "residuo": residuo, "cobertura": cobertura,
            "orientacion": orient, "puntos": n_total, "mapas": usados,
            "regularizacion": reg}


# --------------------------------------------------------------------------
# Puntos de fuga (semilla de pitch y roll)
# --------------------------------------------------------------------------

def segmentos_de(mapa_gris: Any) -> list[tuple[float, float, float, float]]:
    """Segmentos de la imagen (LSD, con Hough probabilístico de reserva)."""
    if cv2 is None:
        return []
    segs: list[tuple[float, float, float, float]] = []
    try:
        lsd = cv2.createLineSegmentDetector()
        lineas = lsd.detect(mapa_gris)[0]
        if lineas is not None:
            for l in lineas:
                x1, y1, x2, y2 = [float(v) for v in l[0]]
                if math.hypot(x2 - x1, y2 - y1) >= 12.0:
                    segs.append((x1, y1, x2, y2))
    except Exception:  # noqa: BLE001 (LSD puede no estar compilado)
        segs = []
    if not segs:
        bordes = cv2.Canny(mapa_gris, 60, 160)
        lineas = cv2.HoughLinesP(bordes, 1, math.pi / 180, 60,
                                 minLineLength=25, maxLineGap=6)
        if lineas is not None:
            for l in lineas[:, 0, :]:
                segs.append((float(l[0]), float(l[1]), float(l[2]), float(l[3])))
    return segs


def semilla_de_fuga(segs: list[tuple[float, float, float, float]],
                    tam: tuple[float, float]) -> dict:
    """Estimación grosera de la vertical y del ángulo de giro de la imagen."""
    w, h = tam
    verticales = []
    for x1, y1, x2, y2 in segs:
        dx, dy = x2 - x1, y2 - y1
        largo = math.hypot(dx, dy)
        if largo < 20:
            continue
        if abs(dy) > 2.2 * abs(dx):     # casi vertical
            verticales.append((x1, y1, x2, y2))
    if len(verticales) < 4:
        return {"pitch": None, "roll": None, "n_verticales": len(verticales)}
    # Punto de fuga vertical por mínimos cuadrados (intersección de rectas).
    ata = [[0.0, 0.0], [0.0, 0.0]]
    atb = [0.0, 0.0]
    for x1, y1, x2, y2 in verticales:
        dx, dy = (x2 - x1) / max(1e-6, math.hypot(x2 - x1, y2 - y1)), \
                 (y2 - y1) / max(1e-6, math.hypot(x2 - x1, y2 - y1))
        nx, ny = -dy, dx            # normal de la recta
        c = nx * x1 + ny * y1
        ata[0][0] += nx * nx
        ata[0][1] += nx * ny
        ata[1][0] += nx * ny
        ata[1][1] += ny * ny
        atb[0] += nx * c
        atb[1] += ny * c
    det = ata[0][0] * ata[1][1] - ata[0][1] * ata[1][0]
    if abs(det) < 1e-6:
        return {"pitch": None, "roll": None, "n_verticales": len(verticales)}
    vy = (ata[0][0] * atb[1] - ata[1][0] * atb[0]) / det
    vx = (atb[0] - ata[0][1] * vy) / max(1e-6, ata[0][0])
    cx, cy = w / 2.0, h / 2.0
    return {
        "vertical": (vx, vy),
        "desvio_x": (vx - cx) / max(1.0, w / 2.0),
        "desvio_y": (vy - cy) / max(1.0, h / 2.0),
        "n_verticales": len(verticales),
    }


# --------------------------------------------------------------------------
# Nelder-Mead acotado (sin dependencias)
# --------------------------------------------------------------------------

def nelder_mead(f: Callable[[list[float]], float], x0: list[float],
                pasos: list[float], limites: list[tuple[float, float]],
                iteraciones: int = 160, tol: float = 1e-4) -> tuple[list[float], float]:
    n = len(x0)

    def acotar(x: list[float]) -> list[float]:
        return [max(limites[i][0], min(limites[i][1], v)) for i, v in enumerate(x)]

    simplex = [acotar(list(x0))]
    for i in range(n):
        p = list(x0)
        p[i] = p[i] + pasos[i]
        simplex.append(acotar(p))
    valores = [f(p) for p in simplex]
    for _ in range(iteraciones):
        orden = sorted(range(n + 1), key=lambda i: valores[i])
        simplex = [simplex[i] for i in orden]
        valores = [valores[i] for i in orden]
        if abs(valores[-1] - valores[0]) <= tol * (abs(valores[0]) + 1e-9):
            break
        centroide = [sum(simplex[i][j] for i in range(n)) / n for j in range(n)]
        peor = simplex[-1]
        reflejo = acotar([centroide[j] + 1.0 * (centroide[j] - peor[j]) for j in range(n)])
        fr = f(reflejo)
        if fr < valores[0]:
            expansion = acotar([centroide[j] + 2.0 * (centroide[j] - peor[j]) for j in range(n)])
            fe = f(expansion)
            simplex[-1], valores[-1] = (expansion, fe) if fe < fr else (reflejo, fr)
        elif fr < valores[-2]:
            simplex[-1], valores[-1] = reflejo, fr
        else:
            contraccion = acotar([centroide[j] + 0.5 * (peor[j] - centroide[j]) for j in range(n)])
            fc = f(contraccion)
            if fc < valores[-1]:
                simplex[-1], valores[-1] = contraccion, fc
            else:
                for i in range(1, n + 1):
                    simplex[i] = acotar([(simplex[i][j] + simplex[0][j]) / 2.0 for j in range(n)])
                    valores[i] = f(simplex[i])
    mejor = min(range(n + 1), key=lambda i: valores[i])
    return simplex[mejor], valores[mejor]


# --------------------------------------------------------------------------
# Autocalibración completa
# --------------------------------------------------------------------------

def _a_params(p: dict) -> list[float]:
    return [p["rumbo"], p["pitch"], p["roll"], p["fov"], p["x"], p["z"], p["alto"]]


def _de_params(base: dict, v: list[float]) -> dict:
    d = dict(base)
    d.update({"rumbo": v[0], "pitch": v[1], "roll": v[2], "fov": v[3],
              "x": v[4], "z": v[5], "alto": v[6]})
    return d


def _limites(prior: dict) -> list[tuple[float, float]]:
    return [
        (prior["rumbo"] - PRIOR["rumbo"], prior["rumbo"] + PRIOR["rumbo"]),
        (max(-85.0, prior["pitch"] - PRIOR["pitch"]), min(88.0, prior["pitch"] + PRIOR["pitch"])),
        (prior["roll"] - PRIOR["roll"], prior["roll"] + PRIOR["roll"]),
        (max(15.0, prior["fov"] * (1 - PRIOR["fov_rel"])), min(170.0, prior["fov"] * (1 + PRIOR["fov_rel"]))),
        (prior["x"] - PRIOR["pos_m"], prior["x"] + PRIOR["pos_m"]),
        (prior["z"] - PRIOR["pos_m"], prior["z"] + PRIOR["pos_m"]),
        (max(0.4, prior["alto"] - PRIOR["alto_m"]), prior["alto"] + PRIOR["alto_m"]),
    ]


def _opt_pose(base: dict, planta: dict, cota: float, mapas: list[dict],
              prior: dict, iteraciones: int = 160,
              geo: dict | None = None) -> tuple[dict, dict]:
    if geo is None:
        geo = preparar_geometria(planta)

    def f(v: list[float]) -> float:
        return coste(_de_params(base, v), planta, cota, mapas, prior, geo)["coste"]

    v0 = _a_params(base)
    lim = _limites(prior)
    # 1) Rejilla gruesa (rumbo, pitch, fov) — barata y evita mínimos locales.
    mejor = (list(v0), f(v0))
    for dyaw in (-10.0, -5.0, 0.0, 5.0, 10.0):
        for dpitch in (-8.0, -4.0, 0.0, 4.0, 8.0):
            for kfov in (0.9, 1.0, 1.1):
                cand = list(v0)
                cand[0] = max(lim[0][0], min(lim[0][1], v0[0] + dyaw))
                cand[1] = max(lim[1][0], min(lim[1][1], v0[1] + dpitch))
                cand[3] = max(lim[3][0], min(lim[3][1], v0[3] * kfov))
                c = f(cand)
                if c < mejor[1]:
                    mejor = (cand, c)
    # 2) Refinamiento continuo.
    v, cv = nelder_mead(f, mejor[0], [1.5, 1.0, 0.8, v0[3] * 0.04, 0.08, 0.08, 0.05],
                        lim, iteraciones=iteraciones)
    pose_final = _de_params(base, v)
    met = coste(pose_final, planta, cota, mapas, prior, geo)
    return pose_final, met


def _ambiguedad(base: dict, planta: dict, cota: float, mapas: list[dict],
                prior: dict, pose_opt: dict, geo: dict | None = None) -> float:
    """Diferencia relativa de coste con el segundo mejor candidato grueso."""
    if geo is None:
        geo = preparar_geometria(planta)

    def f(v: list[float]) -> float:
        return coste(_de_params(base, v), planta, cota, mapas, prior, geo)["coste"]

    v0 = _a_params(pose_opt)
    costes = []
    for dyaw in (-12.0, -6.0, 0.0, 6.0, 12.0):
        for dpitch in (-10.0, -5.0, 0.0, 5.0, 10.0):
            cand = list(v0)
            cand[0] += dyaw
            cand[1] += dpitch
            costes.append(f(cand))
    costes.sort()
    if len(costes) < 2 or costes[0] <= 0:
        return 0.0
    return max(0.0, min(1.0, (costes[1] - costes[0]) / max(1e-6, costes[0])))


def _confianza(met: dict, ambig: float, desplazamiento: float) -> float:
    """Confianza honesta (0..1) a partir de las métricas del ajuste."""
    if met["puntos"] < MIN_PUNTOS:
        return 0.0
    c_res = max(0.0, min(1.0, 1.0 - met["residuo"] / 12.0))
    c_cob = max(0.0, min(1.0, (met["cobertura"] - 0.15) / 0.6))
    c_amb = max(0.0, min(1.0, ambig / 0.15))
    c_ori = max(0.0, min(1.0, 1.0 - met["orientacion"]))
    conf = 0.34 * c_res + 0.26 * c_cob + 0.20 * c_amb + 0.20 * c_ori
    if desplazamiento > 4.0:
        conf *= 0.7
    return round(max(0.0, min(1.0, conf)), 3)


def autocalibrar(camara: dict, planta: dict, cota: float,
                 frames: list[str], opts: dict | None = None) -> dict:
    """Calcula la pose refinada de una cámara contra uno o varios fotogramas."""
    opts = opts or {}
    if cv2 is None:
        return {"ok": False, "error": "OpenCV no disponible en este servidor",
                "motivo": "sin_opencv"}

    mapas = []
    for ruta in frames[:MAX_FRAMES]:
        m = preparar_mapa(ruta)
        if m is not None:
            mapas.append(m)
    if not mapas:
        return {"ok": False, "error": "no hay fotogramas legibles", "motivo": "sin_frames"}

    prior = pose_inicial(camara, cota)
    tam = mapas[0]["tam"]

    # Semilla por puntos de fuga (si hay verticales suficientes).
    semilla = {}
    gris = _leer_gris(frames[0])
    if gris is not None:
        semilla = semilla_de_fuga(segmentos_de(gris), tam)

    base = dict(prior)
    if semilla.get("roll") is not None:
        base["roll"] = _num(semilla.get("roll"), 0.0)

    geo = preparar_geometria(planta)
    candidatos = [prior["lente"]] if prior["lente"] != "rectilinea" else ["rectilinea"]
    # Primero rectilínea; si el residuo es alto, se prueban las demás.
    resultados = {}
    for tipo in candidatos:
        b = dict(base, lente=tipo)
        p, met = _opt_pose(b, planta, cota, mapas, prior, geo=geo)
        resultados[tipo] = (p, met)

    mejor_tipo = candidatos[0]
    mejor_pose, mejor_met = resultados[mejor_tipo]
    if prior["lente"] == "rectilinea" and mejor_met["residuo"] > 6.0:
        for tipo in ("gran_angular", "ojo_de_pez"):
            b = dict(base, lente=tipo)
            if tipo == "gran_angular":
                b["k1"] = -0.25
            p, met = _opt_pose(b, planta, cota, mapas, prior, iteraciones=110, geo=geo)
            mejora = (mejor_met["coste"] - met["coste"]) / max(1e-6, mejor_met["coste"])
            if mejora > 0.15:
                mejor_tipo, mejor_pose, mejor_met = tipo, p, met

    ambig = _ambiguedad(base, planta, cota, mapas, prior, mejor_pose, geo)
    desplaz = math.hypot(mejor_pose["x"] - prior["x"], mejor_pose["z"] - prior["z"])
    conf = _confianza(mejor_met, ambig, desplaz)

    motivo = "ajuste correcto"
    if mejor_met["puntos"] < MIN_PUNTOS:
        motivo = "poca señal: la cámara apenas ve bordes que estén en la maqueta"
    elif mejor_met["cobertura"] < 0.25:
        motivo = "cobertura baja: la maqueta no explica bien lo que ve la cámara"
    elif ambig > 0.02:
        motivo = "pose ambigua: varias posiciones encajan casi igual"

    return {
        "ok": True,
        "pose": {
            "x": round(mejor_pose["x"], 3), "z": round(mejor_pose["z"], 3),
            "alto": round(mejor_pose["alto"], 3),
            "rumbo": round(mejor_pose["rumbo"] % 360.0, 2),
            "pitch": round(mejor_pose["pitch"], 2),
            "roll": round(mejor_pose["roll"], 2),
            "fov": round(mejor_pose["fov"], 2),
        },
        "lente": mejor_tipo,
        "k1": round(_num(mejor_pose.get("k1")), 4),
        "k2": round(_num(mejor_pose.get("k2")), 4),
        "residuo_px": round(mejor_met["residuo"], 2),
        "cobertura": round(mejor_met["cobertura"], 3),
        "ambiguedad": round(ambig, 3),
        "orientacion": round(mejor_met["orientacion"], 3),
        "confianza": conf,
        "puntos_alambre": mejor_met["puntos"],
        "mapas": mejor_met["mapas"],
        "desplazamiento_m": round(desplaz, 3),
        "delta": {
            "rumbo": round(mejor_pose["rumbo"] - prior["rumbo"], 2),
            "pitch": round(mejor_pose["pitch"] - prior["pitch"], 2),
            "fov": round(mejor_pose["fov"] - prior["fov"], 2),
            "x": round(mejor_pose["x"] - prior["x"], 3),
            "z": round(mejor_pose["z"] - prior["z"], 3),
            "alto": round(mejor_pose["alto"] - prior["alto"], 3),
        },
        "pose_inicial": {k: round(_num(v), 3) if isinstance(v, (int, float)) else v
                         for k, v in prior.items()},
        "semilla_fuga": {k: v for k, v in semilla.items() if k != "vertical"},
        "motivo": motivo,
        "maqueta_hash": "",
    }


# --------------------------------------------------------------------------
# Previsualización: alambre + líneas sobre el fotograma real
# --------------------------------------------------------------------------

def dibujar_preview(ruta_frame: str, ruta_salida: str, planta: dict, cota: float,
                    pose_dict: dict, lineas: list[dict] | None = None,
                    color: tuple[int, int, int] = (60, 220, 60),
                    escala: float = 1.0) -> bool:
    """Dibuja el alambre de `pose_dict` (y las líneas) sobre el fotograma."""
    if cv2 is None:
        return False
    img = cv2.imread(ruta_frame, cv2.IMREAD_COLOR)
    if img is None:
        return False
    h, w = img.shape[:2]
    if escala != 1.0:
        img = cv2.resize(img, (int(w * escala), int(h * escala)))
        h, w = img.shape[:2]
    tam = (float(w), float(h))
    cam = cam_de_pose(pose_dict, w / float(h))
    poli = wire.proyectar(wire.aristas_de_planta(planta), cam, cota, canvas=tam,
                          fov_h=cam["fov"], lente_nombre=cam["lente"], tam=tam)
    for pl in poli:
        if pl["peso"] < 0.3:
            continue
        pts = np.array([[int(round(x)), int(round(y))] for x, y, _ in pl["puntos"]], np.int32)
        if len(pts) >= 2:
            cv2.polylines(img, [pts], False, color, 1, cv2.LINE_AA)
    # Eje óptico.
    eje = pose.pixel_de_punto(cam, (cam["x"] + math.cos(math.radians(cam["rumbo"])) * 6.0,
                                    pose.origen_de(cam, cota)[1] - 6.0 * math.tan(math.radians(cam["pitch"])),
                                    cam["z"] + math.sin(math.radians(cam["rumbo"])) * 6.0),
                              cota, canvas=tam, fov_h=cam["fov"],
                              lente_nombre=cam["lente"], tam=tam)
    if eje:
        cv2.drawMarker(img, (int(round(eje[0])), int(round(eje[1]))),
                       color, cv2.MARKER_CROSS, 18, 2)
    for ln in lineas or []:
        pts = [ln.get("ax"), ln.get("az"), ln.get("bx"), ln.get("bz")]
        if any(v is None for v in pts):
            continue
        p1 = pose.pixel_de_punto(cam, (ln["ax"], cota, ln["az"]), cota, canvas=tam,
                                 fov_h=cam["fov"], lente_nombre=cam["lente"], tam=tam)
        p2 = pose.pixel_de_punto(cam, (ln["bx"], cota, ln["bz"]), cota, canvas=tam,
                                 fov_h=cam["fov"], lente_nombre=cam["lente"], tam=tam)
        if p1 and p2:
            cv2.line(img, (int(round(p1[0])), int(round(p1[1]))),
                     (int(round(p2[0])), int(round(p2[1]))), (0, 215, 255), 2)
    os.makedirs(os.path.dirname(os.path.abspath(ruta_salida)), exist_ok=True)
    return bool(cv2.imwrite(ruta_salida, img, [int(cv2.IMWRITE_JPEG_QUALITY), 82]))


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": f"JSON inválido: {exc}"}))
        return 2
    accion = str(payload.get("accion") or "autocalibrar")
    try:
        if accion == "evaluar":
            # Solo mide: ¿cuánto encaja la pose guardada con este fotograma?
            planta = payload.get("planta") or {}
            cota = _num(payload.get("cota"))
            frames = [str(f) for f in (payload.get("frames") or []) if f]
            mapas = [m for m in (preparar_mapa(f) for f in frames[:MAX_FRAMES]) if m]
            if not mapas:
                print(json.dumps({"ok": False, "motivo": "sin_frames"}))
                return 4
            p = payload.get("pose") or {}
            met = coste(p, planta, cota, mapas, p)
            print(json.dumps({
                "ok": True,
                "residuo_px": round(met["residuo"], 2),
                "cobertura": round(met["cobertura"], 3),
                "orientacion": round(met["orientacion"], 3),
                "puntos": met["puntos"],
            }, ensure_ascii=False))
            return 0
        if accion == "preview":
            ok = dibujar_preview(
                str(payload.get("frame") or ""), str(payload.get("salida") or ""),
                payload.get("planta") or {}, _num(payload.get("cota")),
                payload.get("pose") or {}, payload.get("lineas") or [],
                tuple(payload.get("color") or (60, 220, 60)),
                _num(payload.get("escala"), 1.0))
            print(json.dumps({"ok": bool(ok)}))
            return 0 if ok else 3
        camara = payload.get("camara") or {}
        planta = payload.get("planta") or {}
        cota = _num(payload.get("cota"))
        frames = [str(f) for f in (payload.get("frames") or []) if f]
        res = autocalibrar(camara, planta, cota, frames, payload.get("opts") or {})
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 4
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
