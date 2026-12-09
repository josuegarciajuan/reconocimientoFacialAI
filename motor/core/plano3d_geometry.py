"""Geometría del plano 3D — propuesta de posición de líneas de vigilancia.

Traduce una línea dibujada sobre la imagen de una cámara (coordenadas del lienzo
CANVAS_WIDTH × CANVAS_HEIGHT) a un segmento sobre el suelo de la maqueta 3D.

Estrategia (orden de fiabilidad), acordada en el diseño:

1. **Ancla del plano 2D**: si la línea está vinculada a `lineas_plano`, su
   dibujo en el croquis se transforma a metros. Es la referencia más fiable
   porque la colocó una persona sobre el plano. Se corrige con una afinidad
   ajustada por las posiciones conocidas de las cámaras (`plano_px` ↔ x/z de la
   maqueta), para no confiar en un origen de croquis perfecto.
2. **Proyección por cámara**: si no hay ancla, cada extremo se proyecta como un
   rayo desde la cámara (posición, altura, rumbo, FOV, inclinación) y se corta
   con el suelo de su planta. Confianza menor → queda `pendiente`.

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


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def fit_plan_affine(pairs: list[dict]) -> dict[str, float]:
    """Ajusta px->metros con una afinidad diagonal + traslación.

    `pairs`: [{px:[x,y], world:[x,z]}, ...] (>= 2 idealmente).
    Modelo: world_x = sx*px_x + tx ; world_z = sz*px_y + tz.

    Con 0 pares devuelve identidad (usar escala por separado). Con 1 par ajusta
    solo traslación manteniendo escala 1. Los pares con coeficientes degenerados
    se ignoran.
    """
    af = {"sx": 1.0, "tx": 0.0, "sz": 1.0, "tz": 0.0}
    if not pairs:
        return af
    # Mínimos cuadrados desacoplados para x y para z.
    for eje, key in ((0, "x"), (1, "z")):
        xs: list[float] = []
        ys: list[float] = []
        for p in pairs:
            px = p.get("px") or []
            wd = p.get("world") or []
            if len(px) < 2 or len(wd) < 2:
                continue
            xs.append(_num(px[eje]))
            ys.append(_num(wd[0] if key == "x" else wd[1]))
        if len(xs) < 2:
            if len(xs) == 1:
                # Solo traslación.
                af["sx" if key == "x" else "sz"] = 1.0
                af["tx" if key == "x" else "tz"] = ys[0] - xs[0]
            continue
        n = float(len(xs))
        mx = sum(xs) / n
        my = sum(ys) / n
        var = sum((x - mx) ** 2 for x in xs)
        cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        if abs(var) < 1e-9:
            continue
        s = cov / var
        # Una afinidad disparatada (croquis mal escalado) es peor que no ajustar.
        if not math.isfinite(s) or s <= 0.0005 or s > 5.0:
            continue
        af["sx" if key == "x" else "sz"] = s
        af["tx" if key == "x" else "tz"] = my - s * mx
    return af


def apply_plan_affine(af: dict[str, float], px_x: float, px_y: float) -> tuple[float, float]:
    return (
        af["sx"] * px_x + af["tx"],
        af["sz"] * px_y + af["tz"],
    )


def _cam_dir(yaw_deg: float, pitch_deg: float, az: float, el: float) -> tuple[float, float, float]:
    """Dirección unitaria en el mundo para (azimut local, elevación local).

    yaw 0 = +x, 90 = +z (horario visto desde arriba), igual que la maqueta.
    pitch positivo = cámara inclinada hacia abajo.
    """
    yaw = math.radians(yaw_deg)
    forward = (math.cos(yaw), 0.0, math.sin(yaw))
    right = (-math.sin(yaw), 0.0, math.cos(yaw))
    up = (0.0, 1.0, 0.0)
    ce = math.cos(el)
    se = math.sin(el)
    ca = math.cos(az)
    sa = math.sin(az)
    d = [
        forward[i] * ce * ca + right[i] * ce * sa + up[i] * se
        for i in range(3)
    ]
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

    Devuelve (x, z, confianza). Si el rayo no corta el suelo (mira al horizonte
    o hacia arriba), se recorta al alcance sobre la horizontal y baja la
    confianza.
    """
    W, H = canvas
    ox = _num(cam.get("x"))
    oz = _num(cam.get("z"))
    oy = _num(cam.get("alto"), 2.4)
    yaw = _num(cam.get("rumbo"))
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))

    u = (_num(px_x) / max(1.0, W)) - 0.5
    v = (_num(px_y) / max(1.0, H)) - 0.5

    half_h = math.radians(max(10.0, min(170.0, fov_h))) / 2.0
    half_v = math.radians(max(10.0, min(170.0, fov_v))) / 2.0
    az = math.atan(u * 2.0 * math.tan(half_h))
    # v>0 (abajo de la imagen) => mira más hacia abajo => elevación menor.
    el = -math.radians(pitch_deg) - math.atan(v * 2.0 * math.tan(half_v))

    dx, dy, dz = _cam_dir(yaw, pitch_deg, az, el)

    # Intersección con el plano horizontal y = cota.
    if abs(dy) > 1e-6:
        t = (cota - oy) / dy
        if t > 0.2 and t < alcance * 4.0 + 5.0:
            px = ox + dx * t
            pz = oz + dz * t
            return (px, pz, 0.55)
    # Sin corte válido: recorte horizontal al alcance.
    horiz = math.hypot(dx, dz)
    if horiz < 1e-6:
        return (ox, oz, 0.2)
    px = ox + (dx / horiz) * alcance
    pz = oz + (dz / horiz) * alcance
    return (px, pz, 0.3)


def estimate_pitch(cam: dict, cota: float) -> float:
    """Inclinación razonable si no hay calibración: mira al suelo a `alcance`."""
    alto = max(0.5, _num(cam.get("alto"), 2.4))
    alcance = max(1.0, _num(cam.get("alcance"), 8.0))
    dy = max(0.01, alto - cota)
    return math.degrees(math.atan2(dy, alcance))


def _segmento_valido(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return abs(a[0] - b[0]) > 0.03 or abs(a[1] - b[1]) > 0.03


def proponer_linea(
    linea: dict,
    cam: dict | None,
    calib: dict | None,
    cota: float,
    plan_affine: dict[str, float] | None = None,
    canvas: tuple[float, float] = (CANVAS_W, CANVAS_H),
) -> dict:
    """Propone posición 3D de una línea a partir de sus datos.

    Devuelve un dict listo para `lineas3d_guardar_linea` (más un `motivo`).
    """
    # 1) Ancla del plano 2D (la más fiable).
    tiene_plano = all(
        linea.get(k) is not None for k in ("plano_x1", "plano_y1", "plano_x2", "plano_y2")
    ) and str(linea.get("plano_id") or "") != ""
    if tiene_plano:
        af = plan_affine or {"sx": 1.0, "tx": 0.0, "sz": 1.0, "tz": 0.0}
        a = apply_plan_affine(af, _num(linea.get("plano_x1")), _num(linea.get("plano_y1")))
        b = apply_plan_affine(af, _num(linea.get("plano_x2")), _num(linea.get("plano_y2")))
        if _segmento_valido(a, b):
            return {
                "linea_id": int(linea.get("linea_id") or 0),
                "ax": round(a[0], 3), "az": round(a[1], 3),
                "bx": round(b[0], 3), "bz": round(b[1], 3),
                "cota": round(cota, 3), "alto": 2.0,
                "confianza": 0.85, "estado": "sin_verificar", "origen": "plano2d",
                "planta_id": int((cam or {}).get("planta_id") or 0),
                "motivo": "anclada al plano 2D",
            }

    # 2) Proyección por cámara (necesita pose).
    if not cam:
        return {"linea_id": int(linea.get("linea_id") or 0), "omitida": True,
                "motivo": "cámara sin posición en la maqueta"}

    fov_h = _num((calib or {}).get("fov_h"), _num(cam.get("fov"), 68.0))
    fov_v = _num((calib or {}).get("fov_v"), 0.0)
    if fov_v <= 5.0:
        fov_v = math.degrees(2.0 * math.atan(math.tan(math.radians(fov_h) / 2.0) * canvas[1] / canvas[0]))
    pitch = (calib or {}).get("pitch")
    pitch = _num(pitch, estimate_pitch(cam, cota)) if pitch is not None else estimate_pitch(cam, cota)
    if "pitch" in (calib or {}):
        pitch = _num((calib or {}).get("pitch"), estimate_pitch(cam, cota))

    a = pixel_to_floor(cam, _num(linea.get("img_x1")), _num(linea.get("img_y1")),
                       pitch, fov_h, fov_v, cota, canvas)
    b = pixel_to_floor(cam, _num(linea.get("img_x2")), _num(linea.get("img_y2")),
                       pitch, fov_h, fov_v, cota, canvas)
    if not _segmento_valido((a[0], a[1]), (b[0], b[1])):
        return {"linea_id": int(linea.get("linea_id") or 0), "omitida": True,
                "motivo": "proyección degenerada"}

    conf = max(0.15, min(a[2], b[2]))
    return {
        "linea_id": int(linea.get("linea_id") or 0),
        "ax": round(a[0], 3), "az": round(a[1], 3),
        "bx": round(b[0], 3), "bz": round(b[1], 3),
        "cota": round(cota, 3), "alto": 2.0,
        "confianza": round(conf, 3),
        "estado": "pendiente" if conf < 0.5 else "sin_verificar",
        "origen": "auto",
        "planta_id": int(cam.get("planta_id") or 0),
        "motivo": "proyección geométrica por cámara",
    }


def _camara_de(linea: dict, camaras: dict) -> dict | None:
    cid = str(linea.get("camara_id") or "")
    cam = camaras.get(cid) or camaras.get(int(cid) if cid.isdigit() else cid)
    return cam if isinstance(cam, dict) else None


def procesar(payload: dict) -> dict:
    """Punto de entrada del CLI: propone todas las líneas de un local."""
    maqueta = payload.get("maqueta") or {}
    camaras = payload.get("camaras") or {}
    calib = payload.get("calib") or {}
    lineas = payload.get("lineas") or []

    escala = _num(maqueta.get("escala_px_m"), 0.0)

    # Afinidad px->metros a partir de las cámaras colocadas en el croquis.
    pairs: list[dict] = []
    for cid, cam in camaras.items():
        px = cam.get("plano_px") if isinstance(cam, dict) else None
        if isinstance(px, list) and len(px) >= 2:
            w = [ _num(cam.get("x")), _num(cam.get("z")) ]
            pairs.append({"px": [_num(px[0]), _num(px[1])], "world": w})
    if len(pairs) >= 2:
        plan_affine = fit_plan_affine(pairs)
    else:
        # Sin correspondencias suficientes: escala directa del croquis.
        plan_affine = {"sx": escala or 1.0, "tx": 0.0, "sz": escala or 1.0, "tz": 0.0}

    out = []
    for linea in lineas:
        cam = _camara_de(linea, camaras)
        cota = _num((cam or {}).get("cota"), 0.0)
        cid = str(linea.get("camara_id") or "")
        cal = calib.get(cid) or calib.get(int(cid) if cid.isdigit() else cid) or {}
        out.append(proponer_linea(linea, cam, cal, cota, plan_affine))
    return {"lineas": out, "plan_affine": plan_affine}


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
        res = procesar(payload)
    except Exception as exc:  # noqa: BLE001 - el CLI siempre responde JSON
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3
    res["ok"] = True
    print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
