"""Ajuste de pose de cámara con puntos imagen ↔ mundo (calibración manual 3D).

Dos utilidades:

* `sugerir()` — puntos de referencia de la maqueta (esquinas de muro, jambas,
  contorno, mobiliario) proyectados sobre la foto con la pose actual, para
  arrastrarlos hasta su sitio en la interfaz.
* `ajustar()` — pose que mejor explica una lista de pares `{img, world}`.

No usa OpenCV ni PnP: minimiza directamente el error de reproyección con el
MISMO modelo de cámara que proyecta las líneas (`plano3d_pose`), así que la
pose que sale es exactamente la que consumen la geometría y el visor. Para la
optimización reutiliza el Nelder-Mead acotado del autocalibrador.

Puro salvo numpy-free: solo `math` y los módulos hermanos.
"""

from __future__ import annotations

import math
from typing import Any

try:  # paquete (tests)
    from . import plano3d_autocalib as ac
    from . import plano3d_pose as pose
    from . import plano3d_wireframe as wire
except ImportError:  # CLI
    import plano3d_autocalib as ac  # type: ignore
    import plano3d_pose as pose  # type: ignore
    import plano3d_wireframe as wire  # type: ignore

CANVAS_W = pose.CANVAS_W
CANVAS_H = pose.CANVAS_H

MAX_ERROR_PX = 80.0      # recorte del error por punto (robustez ante un par malo)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Puntos de referencia de la maqueta
# --------------------------------------------------------------------------

def hitos_de_planta(planta: dict | None, denso: bool = False) -> list[dict]:
    """Vértices distintivos de la planta (únicos), con nombre legible.

    Con `denso=True` añade puntos intermedios sobre el borde suelo-pared
    (1/4, 1/2 y 3/4 de cada muro de suelo). Sirven de reserva cuando la cámara
    encuadra pocas esquinas: siempre queda la línea del rodapié para arrastrar.
    """
    vistos = set()
    out: list[dict] = []
    aristas = wire.aristas_de_planta(planta or {})
    if denso:
        extra = []
        for a in aristas:
            if a["tipo"] not in ("muro_suelo", "contorno", "puerta_dintel"):
                continue
            for t in (0.25, 0.5, 0.75):
                extra.append({
                    "p1": tuple(a["p1"][i] + (a["p2"][i] - a["p1"][i]) * t for i in range(3)),
                    "p2": tuple(a["p1"][i] + (a["p2"][i] - a["p1"][i]) * t for i in range(3)),
                    "tipo": a["tipo"] + "_medio", "peso": a["peso"] * 0.6,
                })
        aristas = aristas + extra
    for a in aristas:
        for p in (a["p1"], a["p2"]):
            key = (round(p[0], 2), round(p[1], 2), round(p[2], 2))
            if key in vistos:
                continue
            vistos.add(key)
            out.append({"p": (key[0], key[1], key[2]), "tipo": a["tipo"]})
    # Nombre legible y peso por tipo.
    pesos = {"muro_suelo": 1.0, "muro_vert": 1.0, "puerta_jamba": 1.2,
             "puerta_dintel": 0.8, "contorno": 0.9, "mueble": 0.5,
             "ventana": 0.7, "sala": 0.4, "muro_techo": 0.7,
             "muro_suelo_medio": 0.5, "contorno_medio": 0.45,
             "puerta_dintel_medio": 0.35}
    for i, h in enumerate(out):
        h["peso"] = pesos.get(h["tipo"], 0.5)
        h["nombre"] = "%s (%d)" % (h["tipo"].replace("_", " "), i + 1)
    return out


def _en_cuadro(u: float, v: float, tam: tuple[float, float], margen: float = 8.0) -> bool:
    w, h = tam
    return margen <= u <= w - margen and margen <= v <= h - margen


def _proyectar_hitos(planta, cam, cota, tam, caras, ocluir, denso: bool = False) -> list[dict]:
    """Hitos visibles y dentro del encuadre, ya en píxeles del lienzo."""
    origen = pose.origen_de(cam, cota)
    out = []
    for h in hitos_de_planta(planta, denso=denso):
        r = pose.pixel_de_punto(cam, h["p"], cota, canvas=tam,
                                fov_h=_num(cam.get("fov"), 68.0),
                                lente_nombre=cam.get("lente"), tam=tam)
        if r is None or not _en_cuadro(r[0], r[1], tam):
            continue
        if ocluir and wire.bloqueado(origen, h["p"], caras):
            continue
        out.append({
            "nombre": h["nombre"], "tipo": h["tipo"], "peso": h["peso"],
            "world": [round(h["p"][0], 3), round(h["p"][1], 3), round(h["p"][2], 3)],
            "img": [round(r[0], 2), round(r[1], 2)],
            "visible": True,
        })
    return out


def sugerir(planta: dict | None, cam: dict, cota: float,
            tam: tuple[float, float] | None = None, max_puntos: int = 16,
            ocluir: bool = True) -> list[dict]:
    """Puntos de la maqueta visibles en la foto, bien repartidos.

    Devuelve `[{nombre, tipo, peso, world:[x,y,z], img:[u,v], visible}]`.
    La selección usa muestreo de máxima dispersión sobre la imagen, para que
    los puntos no se amontonen en una esquina (lo que daría una calibración
    mala con error pequeño).
    """
    tam = tam or (CANVAS_W, CANVAS_H)
    caras = wire.caras_de_muro(planta) if ocluir else []
    candidatos = _proyectar_hitos(planta, cam, cota, tam, caras, ocluir)
    if len(candidatos) < 6:
        # Pocas esquinas a la vista: se añaden puntos del rodapié.
        candidatos = _proyectar_hitos(planta, cam, cota, tam, caras, ocluir, denso=True)
    if not candidatos:
        return []
    # Muestreo de máxima dispersión (farthest point sampling) ponderado.
    orden = sorted(candidatos, key=lambda c: -c["peso"])
    elegidos = [orden[0]]
    resto = orden[1:]
    while resto and len(elegidos) < max_puntos:
        def dist_min(c):
            return min(math.hypot(c["img"][0] - e["img"][0], c["img"][1] - e["img"][1])
                       for e in elegidos)
        resto.sort(key=lambda c: (-dist_min(c), -c["peso"]))
        elegidos.append(resto.pop(0))
    return elegidos


# --------------------------------------------------------------------------
# Ajuste de pose por mínimos cuadrados (Nelder-Mead de 7 parámetros)
# --------------------------------------------------------------------------

def _cam_de_params(base: dict, v: list[float]) -> dict:
    d = dict(base)
    d.update({"x": v[0], "z": v[1], "alto": v[2], "rumbo": v[3] % 360.0,
              "pitch": v[4], "roll": v[5], "fov": v[6]})
    return d


def _params_de_pose(p: dict) -> list[float]:
    """Vector de parámetros tolerante a claves ausentes."""
    return [_num(p.get("x")), _num(p.get("z")),
            max(0.3, _num(p.get("alto"), 2.4)),
            _num(p.get("rumbo")), _num(p.get("pitch")), _num(p.get("roll")),
            max(15.0, _num(p.get("fov"), 68.0))]


def residuos_de(puntos: list[dict], cam: dict, cota: float,
                tam: tuple[float, float] | None = None) -> list[float]:
    """Error de reproyección (px) de cada par imagen↔mundo."""
    tam = tam or (CANVAS_W, CANVAS_H)
    out = []
    for p in puntos:
        wd = p.get("world") or [0, 0, 0]
        img = p.get("img") or [0, 0]
        # `world` puede venir con 2 valores (solo suelo): se usa la cota.
        if len(wd) >= 3:
            pt = (_num(wd[0]), _num(wd[1]), _num(wd[2]))
        else:
            pt = (_num(wd[0]), cota, _num(wd[1]))
        r = pose.pixel_de_punto(cam, pt, cota, canvas=tam,
                                fov_h=_num(cam.get("fov"), 68.0),
                                lente_nombre=cam.get("lente"), tam=tam)
        if r is None:
            out.append(999.0)
            continue
        out.append(math.hypot(r[0] - _num(img[0]), r[1] - _num(img[1])))
    return out


def ajustar(puntos: list[dict], pose0: dict, cota: float = 0.0,
            tam: tuple[float, float] | None = None,
            iteraciones: int = 220,
            reproyectar: list[list[float]] | None = None) -> dict:
    """Busca la pose que mejor explica los pares dados.

    `pose0` es la pose de partida (la de la maqueta o la calibración actual):
    actúa de prior. Devuelve `{pose, residuo_px, residuos, n, fiable}`.
    """
    tam = tam or (CANVAS_W, CANVAS_H)
    pares = [p for p in (puntos or []) if isinstance(p, dict)
             and isinstance(p.get("img"), list) and isinstance(p.get("world"), list)
             and len(p["img"]) >= 2 and len(p["world"]) >= 2]
    if len(pares) < 4:
        return {"ok": False, "error": "Se necesitan al menos 4 puntos.", "n": len(pares)}

    base = dict(pose0)
    v0 = _params_de_pose(base)
    # Límites generosos: la pose inicial puede estar bastante equivocada, pero
    # no se permite dar la vuelta a la cámara por un error de marcado.
    lim = [
        (-200.0, 200.0), (-200.0, 200.0), (0.2, 12.0),
        (v0[3] - 90.0, v0[3] + 90.0),
        (max(-85.0, v0[4] - 55.0), min(88.0, v0[4] + 55.0)),
        (-45.0, 45.0),
        (max(12.0, v0[6] * 0.55), min(172.0, v0[6] * 1.7)),
    ]

    DELTA = 6.0   # px: dentro de esto el error cuenta al cuadrado (suave)

    def coste(v: list[float]) -> float:
        cam = _cam_de_params(base, v)
        errs = residuos_de(pares, cam, cota, tam)
        # Huber: cuadrático cerca, lineal lejos. Suave (Nelder-Mead lo agradece)
        # y robusto ante un punto mal marcado.
        total = 0.0
        for e in errs:
            e = min(e, MAX_ERROR_PX)
            total += e * e if e <= DELTA else DELTA * (2.0 * e - DELTA)
        return total / max(1, len(errs))

    # Rejilla gruesa barata + multiarranque: con puntos casi coplanares hay
    # valles estrechos y un único arranque se queda atrapado.
    semillas = [(list(v0), coste(v0))]
    for dyaw in (-30.0, -15.0, 0.0, 15.0, 30.0):
        for dpitch in (-15.0, -7.0, 0.0, 7.0, 15.0):
            for kfov in (0.8, 1.0, 1.25):
                cand = list(v0)
                cand[3] = min(lim[3][1], max(lim[3][0], v0[3] + dyaw))
                cand[4] = min(lim[4][1], max(lim[4][0], v0[4] + dpitch))
                cand[6] = min(lim[6][1], max(lim[6][0], v0[6] * kfov))
                semillas.append((cand, coste(cand)))
    semillas.sort(key=lambda s: s[1])

    pasos = [0.5, 0.5, 0.2, 3.0, 2.0, 1.0, max(1.0, v0[6] * 0.06)]
    mejor_v, mejor_c = semillas[0]
    for semilla, c0 in semillas[:4]:
        vv, cc = ac.nelder_mead(coste, semilla, pasos, lim,
                                iteraciones=max(200, iteraciones), tol=1e-5)
        if cc < mejor_c:
            mejor_v, mejor_c = vv, cc
    v = mejor_v
    cam = _cam_de_params(base, v)
    errs = residuos_de(pares, cam, cota, tam)
    media = sum(errs) / len(errs)
    fin = {
        "ok": True,
        "pose": {"x": round(cam["x"], 3), "z": round(cam["z"], 3),
                 "alto": round(cam["alto"], 3),
                 "rumbo": round(cam["rumbo"] % 360.0, 2),
                 "pitch": round(cam["pitch"], 2), "roll": round(cam["roll"], 2),
                 "fov": round(cam["fov"], 2)},
        "residuo_px": round(media, 2),
        "residuos": [round(e, 2) for e in errs],
        "atipico": (max(range(len(errs)), key=lambda i: errs[i])
                    if errs and max(errs) > 4 * max(1.0, media) else None),
        "n": len(pares),
        "fiable": bool(media <= 8.0 and len(pares) >= 6),
        "lente": cam.get("lente") or "rectilinea",
        "k1": _num(cam.get("k1")), "k2": _num(cam.get("k2")),
    }
    # Proyección de puntos extra con la pose nueva (para recolocar las asas
    # que el usuario no ha arrastrado).
    if reproyectar:
        proy = []
        for wd in reproyectar:
            if not isinstance(wd, list) or len(wd) < 2:
                proy.append(None)
                continue
            if len(wd) >= 3:
                pt = (_num(wd[0]), _num(wd[1]), _num(wd[2]))
            else:
                pt = (_num(wd[0]), cota, _num(wd[1]))
            r = pose.pixel_de_punto(cam, pt, cota, canvas=tam,
                                    fov_h=_num(cam.get("fov"), 68.0),
                                    lente_nombre=cam.get("lente"), tam=tam)
            proy.append([round(r[0], 2), round(r[1], 2)] if r else None)
        fin["proyeccion"] = proy
    return fin


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main() -> int:
    import json
    import sys

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": "JSON inválido: %s" % exc}))
        return 2
    accion = str(payload.get("accion") or "sugerir")
    try:
        planta = payload.get("planta") or {}
        cota = _num(payload.get("cota"))
        cam = payload.get("pose") or payload.get("camara") or {}
        tam = payload.get("tam")
        tam = (float(tam[0]), float(tam[1])) if isinstance(tam, list) and len(tam) >= 2 else None
        if accion == "sugerir":
            pts = sugerir(planta, cam, cota, tam,
                          int(payload.get("max") or 16),
                          bool(payload.get("ocluir", True)))
            print(json.dumps({"ok": True, "puntos": pts, "n": len(pts)},
                             ensure_ascii=False))
            return 0
        if accion == "ajustar":
            res = ajustar(payload.get("puntos") or [], cam, cota, tam,
                          int(payload.get("iteraciones") or 220),
                          payload.get("reproyectar") or None)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 4
        print(json.dumps({"ok": False, "error": "acción no válida"}))
        return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
