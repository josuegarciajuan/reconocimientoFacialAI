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

CANVAS_W = 750.0
CANVAS_H = 562.0
ALGORITMO_VERSION = 2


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
    return math.degrees(2.0 * math.atan(math.tan(math.radians(fov_h) / 2.0) * canvas[1] / canvas[0]))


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
    """
    W, H = canvas
    ox = _num(cam.get("x"))
    oz = _num(cam.get("z"))
    oy = cam_mount_height(cam, cota)
    yaw = _num(cam.get("rumbo"))
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))

    u = (_num(px_x) / max(1.0, W)) - 0.5
    v = (_num(px_y) / max(1.0, H)) - 0.5

    half_h = math.radians(max(10.0, min(170.0, fov_h))) / 2.0
    half_v = math.radians(max(10.0, min(170.0, fov_v))) / 2.0
    az = math.atan(u * 2.0 * math.tan(half_h))
    el = -math.radians(pitch_deg) - math.atan(v * 2.0 * math.tan(half_v))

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


def _finalizar(lid: int, raw: list[list[float]], contorno, huecos, cota: float,
               conf: float, estado: str, origen: str, planta_id: int, motivo: str) -> dict:
    rec = recortar_a_planta(raw, contorno, huecos)
    if len(rec) < 2:
        # Fuera del contorno: se conserva la propuesta pero marcada para revisar.
        rec = [[round(_num(p[0]), 3), round(_num(p[1]), 3)] for p in raw]
        conf = max(0.15, conf * 0.5)
        estado = "pendiente"
        motivo += " (fuera del contorno; revisar)"
    return _resultado(lid, rec, cota, conf, estado, origen, planta_id, motivo)


def proponer_linea(linea: dict, cam: dict | None, calib: dict | None, cota: float,
                   plan_affine: dict | None, planta: dict, plano2d: dict | None,
                   canvas: tuple[float, float] = (CANVAS_W, CANVAS_H)) -> dict:
    lid = int(linea.get("linea_id") or 0)
    planta_id = int((cam or {}).get("planta_id") or planta.get("id") or 0)
    contorno = planta.get("contorno") or []
    huecos = planta.get("huecos") or []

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
            return _finalizar(lid, [list(a), list(b)], contorno, huecos, cota,
                              0.9, "verificada", "calibrada", planta_id, "homografía de cámara")

    # 2) Ancla del plano 2D (escala lienzo->croquis + afinidad).
    tiene_plano = all(linea.get(k) is not None for k in
                      ("plano_x1", "plano_y1", "plano_x2", "plano_y2")) \
        and str(linea.get("plano_id") or "") != ""
    if tiene_plano:
        af = plan_affine or {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0, "f": 0.0}
        sx, sy = canvas_to_plan_scale(plano2d)
        ax, az = apply_plan_affine(af, _num(linea.get("plano_x1")) * sx, _num(linea.get("plano_y1")) * sy)
        bx, bz = apply_plan_affine(af, _num(linea.get("plano_x2")) * sx, _num(linea.get("plano_y2")) * sy)
        return _finalizar(lid, [[ax, az], [bx, bz]], contorno, huecos, cota,
                          0.8, "sin_verificar", "plano2d", planta_id,
                          "anclada al plano 2D (escala corregida)")

    # 3) Proyección por cámara.
    if not cam:
        return {"linea_id": lid, "omitida": True, "motivo": "cámara sin posición en la maqueta"}

    fov_h = _num(calib.get("fov_h"), _num(cam.get("fov"), 68.0))
    fov_v = _num(calib.get("fov_v"), 0.0)
    if fov_v <= 5.0:
        fov_v = fov_vertical(fov_h, canvas)
    pitch = _num(calib.get("pitch"), estimate_pitch(cam, cota))

    a = pixel_to_floor(cam, _num(linea.get("img_x1")), _num(linea.get("img_y1")),
                       pitch, fov_h, fov_v, cota, canvas)
    b = pixel_to_floor(cam, _num(linea.get("img_x2")), _num(linea.get("img_y2")),
                       pitch, fov_h, fov_v, cota, canvas)
    conf = max(0.15, min(a[2], b[2]))
    estado = "pendiente" if conf < 0.6 else "sin_verificar"
    return _finalizar(lid, [[a[0], a[1]], [b[0], b[1]]], contorno, huecos, cota,
                      conf, estado, "auto", planta_id, "proyección geométrica por cámara")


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
        out.append(proponer_linea(linea, cam, cal, cota, plan_affine, planta, plano2d))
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
