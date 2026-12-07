"""CLI de inspección de las zonas de caras aprendidas — motor/face_zones.py

Uso (sin dependencias nuevas, solo la biblioteca estándar + el motor):

    python3 -m motor.face_zones show --all
    python3 -m motor.face_zones show --cam 17 --ruta . --local-id 1
    python3 -m motor.face_zones show --cam 17 --res 1920x1080
    python3 -m motor.face_zones reset --cam 17 --yes
    python3 -m motor.face_zones reset --all --yes

Las zonas se almacenan en ``motor/calib/face_zones/<local>/<cam>.json`` (ver
``motor/core/face_zones_store.py``). Este CLI SOLO lee/escribe esos ficheros:
no toca cámaras, ni BD, ni modelos.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys

from motor.core.face_zones_store import cargar, reset, ruta_zonas


def _parse_res(texto: str | None) -> tuple[int, int] | None:
    if not texto:
        return None
    try:
        w, h = texto.lower().replace("*", "x").split("x", 1)
        return int(w), int(h)
    except (ValueError, AttributeError):
        return None


def _camaras(ruta: str, local_id: int) -> list[str]:
    directorio = os.path.join(os.path.abspath(ruta), "motor", "calib",
                              "face_zones", str(int(local_id)))
    if not os.path.isdir(directorio):
        return []
    cams = []
    for path in glob.glob(os.path.join(directorio, "*.json")):
        cams.append(os.path.splitext(os.path.basename(path))[0])
    return sorted(cams)


def _factor_banda(model, fila: int) -> float | None:
    gh = max(1, int(model.grid_h))
    med = model.median_side_norm((0.0, fila / gh, 1.0, (fila + 1) / gh))
    if med is None:
        return None
    # La resolución la aporta el llamador; aquí solo hay normalizado.
    return med


def _mostrar(ruta: str, local_id: int, cam: str, res: tuple[int, int] | None) -> int:
    model = cargar(ruta, local_id, cam, force=True)
    if res is None and model.frame_w and model.frame_h:
        res = (model.frame_w, model.frame_h)

    print(f"== cámara {cam} (local {local_id}) ==")
    print(f"  n_faces : {model.n_faces}")
    print(f"  ready   : {'sí' if model.ready else 'no'}"
          f"  (min_faces={model.min_faces}, min_hours={model.min_hours})")
    horas = sorted(h for h, n in model.hours.items() if n > 0)
    print(f"  horas   : {', '.join(str(h) for h in horas) or '(ninguna)'}")
    if res:
        print(f"  frame   : {res[0]}x{res[1]}")

    zonas = model.zones()
    if not zonas:
        print("  zonas   : (sin detecciones todavía)")
        return 0
    print(f"  zonas   : {len(zonas)}")
    for i, z in enumerate(zonas, 1):
        texto = ("x1={:.3f} y1={:.3f} x2={:.3f} y2={:.3f}".format(*z))
        if res:
            px = (int(round(z[0] * res[0])), int(round(z[1] * res[1])),
                  int(round(z[2] * res[0])), int(round(z[3] * res[1])))
            texto += f"  -> píxeles ({px[0]},{px[1]})-({px[2]},{px[3]})"
        factor = model.upscale_for(z, frame_w=(res[0] if res else 1920.0))
        texto += f"  factor≈{factor:.2f}"
        print(f"    Z{i}: {texto}")

    if res:
        print("  bandas verticales con datos (mediana del lado en px, factor):")
        for fila in range(model.grid_h):
            med = _factor_banda(model, fila)
            if med is None:
                continue
            med_px = med * res[0]
            if med_px <= 0:
                continue
            factor = model.upscale_for(
                (0.0, fila / model.grid_h, 1.0, (fila + 1) / model.grid_h),
                frame_w=res[0])
            print(f"    banda {fila:2d}: lado≈{med_px:5.1f} px  factor≈{factor:.2f}")
    return 0


def _reset(ruta: str, local_id: int, cam: str, yes: bool) -> int:
    path = ruta_zonas(ruta, local_id, cam)
    if not yes:
        print(f"se borrará {path} (usa --yes para confirmar)")
        return 1
    existed = reset(ruta, local_id, cam)
    print(f"cámara {cam}: {'borrada' if existed else 'no existía'} ({path})")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Inspección de las zonas de caras autocalibradas (spec 34, F2)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _comunes(p):
        p.add_argument("--ruta", default=".", help="raíz del proyecto (defecto .)")
        p.add_argument("--local-id", type=int, default=1, help="local (defecto 1)")

    sp_show = sub.add_parser("show", help="muestra el modelo de una cámara o todas")
    _comunes(sp_show)
    g = sp_show.add_mutually_exclusive_group()
    g.add_argument("--cam", default=None, help="id de cámara")
    g.add_argument("--all", action="store_true", help="todas las cámaras")
    sp_show.add_argument("--res", default=None,
                         help="resolución nativa WxH para imprimir en píxeles")

    sp_reset = sub.add_parser("reset", help="borra el modelo de una cámara o todas")
    _comunes(sp_reset)
    g = sp_reset.add_mutually_exclusive_group()
    g.add_argument("--cam", default=None, help="id de cámara")
    g.add_argument("--all", action="store_true", help="todas las cámaras")
    sp_reset.add_argument("--yes", action="store_true", help="confirma el borrado")

    args = ap.parse_args(argv)
    res = _parse_res(getattr(args, "res", None))
    if getattr(args, "res", None) and res is None:
        print("error: --res debe ser WxH (p. ej. 1920x1080)", file=sys.stderr)
        return 2

    if args.cmd == "show":
        if args.cam:
            cams = [str(args.cam)]
        else:
            cams = _camaras(args.ruta, args.local_id)
            if not cams:
                print("no hay modelos de zonas guardados")
                return 0
        for cam in cams:
            _mostrar(args.ruta, args.local_id, cam, res)
        return 0

    # reset
    if args.cam:
        cams = [str(args.cam)]
    else:
        cams = _camaras(args.ruta, args.local_id)
        if not cams:
            print("no hay modelos de zonas guardados")
            return 0
    rc = 0
    for cam in cams:
        rc = max(rc, _reset(args.ruta, args.local_id, cam, args.yes))
    return rc


if __name__ == "__main__":
    sys.exit(main())
