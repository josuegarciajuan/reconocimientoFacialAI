"""Alambre (wireframe) proyectado de la maqueta del plano 3D.

Convierte la maqueta en aristas 3D con peso, las proyecta al fotograma de una
cámara y descarta lo que queda ocluido o detrás. Es la referencia que usa el
autocalibrador para comparar con los bordes reales del directo.

Los pesos expresan cuánta confianza merece cada arista como referencia:

* muros y vanos de puerta: 1.0 (estructura fija),
* límite suelo/muro y contorno: 0.6-1.0,
* mobiliario: 0.35 (se mueve y se tapa),
* salas: 0.25 (solo un cambio de material en el suelo).

Puro salvo el uso puntual de `punto_en_poligono` de la geometría.
"""

from __future__ import annotations

import math
from typing import Any

try:  # paquete (tests)
    from . import plano3d_pose as pose
    from .plano3d_geometry import punto_en_poligono
except ImportError:  # CLI
    import plano3d_pose as pose  # type: ignore
    from plano3d_geometry import punto_en_poligono  # type: ignore

CANVAS_W = pose.CANVAS_W
CANVAS_H = pose.CANVAS_H

ALTO_PUERTA = 2.05
PASO_MUESTREO_M = 0.30     # separación de muestras a lo largo de una arista
MIN_MUESTRAS = 3
MAX_MUESTRAS = 24


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _arista(p1, p2, tipo: str, peso: float) -> dict:
    return {"p1": tuple(p1), "p2": tuple(p2), "tipo": tipo, "peso": float(peso)}


def aristas_de_planta(planta: dict | None, con_mobiliario: bool = True) -> list[dict]:
    """Aristas 3D con peso de una planta de la maqueta."""
    planta = planta or {}
    cota = _num(planta.get("cota"))
    alto = max(0.5, _num(planta.get("alto"), 2.7))
    out: list[dict] = []

    for m in planta.get("muros") or []:
        x1, z1 = _num(m.get("x1")), _num(m.get("z1"))
        x2, z2 = _num(m.get("x2")), _num(m.get("z2"))
        if math.hypot(x2 - x1, z2 - z1) < 0.05:
            continue
        h = max(0.5, _num(m.get("alto"), alto))
        out.append(_arista((x1, cota, z1), (x2, cota, z2), "muro_suelo", 1.0))
        out.append(_arista((x1, cota + h, z1), (x2, cota + h, z2), "muro_techo", 0.9))
        out.append(_arista((x1, cota, z1), (x1, cota + h, z1), "muro_vert", 0.9))
        out.append(_arista((x2, cota, z2), (x2, cota + h, z2), "muro_vert", 0.9))

    contorno = planta.get("contorno") or []
    for i in range(len(contorno)):
        j = (i + 1) % len(contorno)
        a, b = contorno[i], contorno[j]
        out.append(_arista((_num(a[0]), cota, _num(a[1])),
                           (_num(b[0]), cota, _num(b[1])), "contorno", 0.6))

    for s in planta.get("salas") or []:
        c = s.get("contorno") or []
        for i in range(len(c)):
            j = (i + 1) % len(c)
            a, b = c[i], c[j]
            out.append(_arista((_num(a[0]), cota + 0.01, _num(a[1])),
                               (_num(b[0]), cota + 0.01, _num(b[1])), "sala", 0.25))

    for p in planta.get("puertas") or []:
        x, z = _num(p.get("x")), _num(p.get("z"))
        ancho = max(0.4, _num(p.get("ancho"), 0.9))
        if str(p.get("eje") or "x").lower() == "z":
            a, b = (x, z - ancho / 2.0), (x, z + ancho / 2.0)
        else:
            a, b = (x - ancho / 2.0, z), (x + ancho / 2.0, z)
        out.append(_arista((a[0], cota, a[1]), (a[0], cota + ALTO_PUERTA, a[1]), "puerta_jamba", 1.0))
        out.append(_arista((b[0], cota, b[1]), (b[0], cota + ALTO_PUERTA, b[1]), "puerta_jamba", 1.0))
        out.append(_arista((a[0], cota + ALTO_PUERTA, a[1]),
                           (b[0], cota + ALTO_PUERTA, b[1]), "puerta_dintel", 0.8))

    for v in planta.get("ventanas") or []:
        x, z = _num(v.get("x")), _num(v.get("z"))
        ancho = max(0.3, _num(v.get("ancho"), 1.2))
        y0 = cota + max(0.3, _num(v.get("alto_ini"), 0.9))
        y1 = cota + max(0.6, _num(v.get("alto_fin"), 2.1))
        if str(v.get("eje") or "x").lower() == "z":
            a, b = (x, z - ancho / 2.0), (x, z + ancho / 2.0)
        else:
            a, b = (x - ancho / 2.0, z), (x + ancho / 2.0, z)
        out.append(_arista((a[0], y0, a[1]), (b[0], y0, b[1]), "ventana", 0.7))
        out.append(_arista((a[0], y1, a[1]), (b[0], y1, b[1]), "ventana", 0.7))

    if con_mobiliario:
        for mo in planta.get("mobiliario") or []:
            x, z = _num(mo.get("x")), _num(mo.get("z"))
            w = max(0.2, _num(mo.get("w"), 0.8))
            d = max(0.2, _num(mo.get("d"), 0.8))
            h = max(0.3, _num(mo.get("alto"), 0.75))
            giro = math.radians(_num(mo.get("giro")))
            cg, sg = math.cos(giro), math.sin(giro)
            esquinas = []
            for dx, dz in ((-w / 2, -d / 2), (w / 2, -d / 2), (w / 2, d / 2), (-w / 2, d / 2)):
                esquinas.append((x + dx * cg - dz * sg, z + dx * sg + dz * cg))
            for i in range(4):
                j = (i + 1) % 4
                out.append(_arista((esquinas[i][0], cota + h, esquinas[i][1]),
                                   (esquinas[j][0], cota + h, esquinas[j][1]), "mueble", 0.35))
                out.append(_arista((esquinas[i][0], cota, esquinas[i][1]),
                                   (esquinas[i][0], cota + h, esquinas[i][1]), "mueble", 0.3))
    return out


def caras_de_muro(planta: dict | None) -> list[dict]:
    """Cuadriláteros 3D de los muros (para el test de oclusión)."""
    planta = planta or {}
    cota = _num(planta.get("cota"))
    alto = max(0.5, _num(planta.get("alto"), 2.7))
    caras = []
    for m in planta.get("muros") or []:
        x1, z1 = _num(m.get("x1")), _num(m.get("z1"))
        x2, z2 = _num(m.get("x2")), _num(m.get("z2"))
        h = max(0.5, _num(m.get("alto"), alto))
        caras.append({
            "a": (x1, cota, z1), "b": (x2, cota, z2),
            "c": (x2, cota + h, z2), "d": (x1, cota + h, z1),
        })
    return caras


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def bloqueado(origen, punto, caras: list[dict], margen: float = 0.03) -> bool:
    """¿El segmento cámara→punto atraviesa un muro antes de llegar?

    Test geométrico exacto en 3D (plano del muro + coordenadas baricéntricas),
    no una aproximación por profundidad de esquinas.
    """
    d = _sub(punto, origen)
    for cara in caras:
        a, b, c = cara["a"], cara["b"], cara["c"]
        n = _cross(_sub(b, a), _sub(c, a))
        den = _dot(n, d)
        if abs(den) < 1e-9:
            continue
        t = _dot(n, _sub(a, origen)) / den
        if t <= margen or t >= 1.0 - 1e-6:
            continue
        h = (origen[0] + d[0] * t, origen[1] + d[1] * t, origen[2] + d[2] * t)
        u = _dot(_sub(h, a), _sub(b, a)) / max(1e-9, _dot(_sub(b, a), _sub(b, a)))
        v = _dot(_sub(h, a), _sub(cara["d"], a)) / max(1e-9, _dot(_sub(cara["d"], a), _sub(cara["d"], a)))
        if 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0:
            return True
    return False


def _muestras_arista(a: dict) -> int:
    largo = math.dist(a["p1"], a["p2"])
    n = int(round(largo / PASO_MUESTREO_M)) + 1
    return max(MIN_MUESTRAS, min(MAX_MUESTRAS, n))


def proyectar(aristas: list[dict], cam: dict, cota: float,
              canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
              fov_h: float | None = None, fov_v: float | None = None,
              lente_nombre: str | None = None,
              tam: tuple[float, float] | None = None) -> list[dict]:
    """Proyecta las aristas al fotograma.

    Devuelve una lista de polilíneas `{"puntos": [(u,v,prof), ...], "tipo",
    "peso"}`. Una arista puede partirse en varias si sale y entra del encuadre.
    """
    out: list[dict] = []
    fh = fov_h if fov_h is not None else _num(cam.get("fov"), 68.0)
    for a in aristas:
        n = _muestras_arista(a)
        tramo: list[tuple[float, float, float]] = []
        tipo, peso = a["tipo"], a["peso"]
        for i in range(n):
            t = i / (n - 1)
            p = (a["p1"][0] + (a["p2"][0] - a["p1"][0]) * t,
                 a["p1"][1] + (a["p2"][1] - a["p1"][1]) * t,
                 a["p1"][2] + (a["p2"][2] - a["p1"][2]) * t)
            r = pose.pixel_de_punto(cam, p, cota, canvas, fh, fov_v, lente_nombre, tam)
            if r is None:
                if len(tramo) >= 2:
                    out.append({"puntos": tramo, "tipo": tipo, "peso": peso})
                tramo = []
                continue
            tramo.append(r)
        if len(tramo) >= 2:
            out.append({"puntos": tramo, "tipo": tipo, "peso": peso})
    return out


def puntos_visibles(planta: dict | None, cam: dict, cota: float,
                    canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
                    paso_m: float = 0.30, con_mobiliario: bool = True,
                    fov_h: float | None = None, fov_v: float | None = None,
                    lente_nombre: str | None = None,
                    tam: tuple[float, float] | None = None,
                    ocluir: bool = True) -> tuple[list[dict], list[dict]]:
    """Puntos del alambre visibles y polilíneas proyectadas.

    Descarta lo que queda detrás de la cámara, fuera del fotograma o tapado por
    un muro. La oclusión se resuelve en 3D (exacta), así que no depende de la
    lente ni del tamaño de la imagen.
    """
    fh = fov_h if fov_h is not None else _num(cam.get("fov"), 68.0)
    caras = caras_de_muro(planta) if ocluir else []
    origen = pose.origen_de(cam, cota)
    aristas = aristas_de_planta(planta, con_mobiliario)
    # Las aristas de un muro no pueden taparse a sí mismas: se excluye su cara.
    pts: list[dict] = []
    poli: list[dict] = []
    for a in aristas:
        n = max(2, min(60, int(round(math.dist(a["p1"], a["p2"]) / paso_m)) + 1))
        tramo: list[tuple[float, float, float]] = []
        visibles: list[dict] = []
        for i in range(n):
            t = i / (n - 1)
            p = (a["p1"][0] + (a["p2"][0] - a["p1"][0]) * t,
                 a["p1"][1] + (a["p2"][1] - a["p1"][1]) * t,
                 a["p1"][2] + (a["p2"][2] - a["p1"][2]) * t)
            r = pose.pixel_de_punto(cam, p, cota, canvas, fh, fov_v, lente_nombre, tam)
            if r is None:
                if len(tramo) >= 2:
                    poli.append({"puntos": tramo, "tipo": a["tipo"], "peso": a["peso"]})
                tramo = []
                continue
            tramo.append(r)
            if ocluir and bloqueado(origen, p, caras):
                continue
            visibles.append({"x": r[0], "y": r[1], "prof": r[2],
                             "peso": a["peso"], "tipo": a["tipo"]})
        if len(tramo) >= 2:
            poli.append({"puntos": tramo, "tipo": a["tipo"], "peso": a["peso"]})
        pts.extend(visibles)
    if tam:
        pts = recortar_al_fotograma(pts, tam)
    return pts, poli


def recortar_al_fotograma(puntos: list[dict], tam: tuple[float, float]) -> list[dict]:
    """Se queda con los puntos dentro del fotograma (margen 0)."""
    w, h = tam
    return [p for p in puntos if 0 <= p["x"] < w and 0 <= p["y"] < h]


def muestras_3d(planta: dict | None, paso_m: float = 0.35,
                con_mobiliario: bool = True) -> list[dict]:
    """Puntos 3D a lo largo de las aristas (independientes de la pose).

    Precalcular esto permite evaluar cientos de poses sin volver a construir
    la geometría; es lo que hace viable el ajuste en tiempo razonable.
    """
    out: list[dict] = []
    for a in aristas_de_planta(planta, con_mobiliario):
        p1, p2 = a["p1"], a["p2"]
        largo = math.dist(p1, p2)
        if largo < 1e-6:
            continue
        n = max(2, min(60, int(round(largo / paso_m)) + 1))
        ux = (p2[0] - p1[0]) / largo
        uy = (p2[1] - p1[1]) / largo
        uz = (p2[2] - p1[2]) / largo
        for i in range(n):
            t = i / (n - 1)
            out.append({
                "p": (p1[0] + (p2[0] - p1[0]) * t,
                      p1[1] + (p2[1] - p1[1]) * t,
                      p1[2] + (p2[2] - p1[2]) * t),
                "dir": (ux, uy, uz),
                "peso": a["peso"],
                "tipo": a["tipo"],
            })
    return out
