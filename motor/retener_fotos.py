"""Retención de fotos no portada — motor/retener_fotos.py

Desde F4 (spec 34) el clasificador **ya no borra fotos**: cada pase guarda su
evidencia y una de ellas es la portada. Para que el disco no crezca sin límite se
purgan solo las fotos que cumplen TODAS estas condiciones:

1. `es_portada = 0`;
2. su persona está `confirmada` (nunca se toca una tentativa: es evidencia viva
   de una posible fusión);
3. tienen más de `--dias` (por defecto `RF_AVIST_RETENCION_DIAS` o 30).

**Dry-run por defecto**: imprime lo que borraría. Con `--apply` borra la fila y
el fichero de imagen (si existe), y deja el recuento en el log.

Uso:
    python3 -m motor.retener_fotos --ruta . [--dias 30] [--apply] [--local-id 1]

En producción lo lanza el timer de retención existente
(`rf-reten-backups.timer`) o uno nuevo; nunca se ejecuta en el arranque del stream.
"""
from __future__ import annotations

import argparse
import os
import sys

from motor.core.identity_db import IdentityDBError, mysql_runner

SQL_CANDIDATAS = """
SELECT f.id, f.estancia_id, f.nombre_real_antesconversion
FROM fotos f
JOIN estancias e ON e.id = f.estancia_id
JOIN personas p ON p.id = e.persona_id
WHERE f.es_portada = 0
  AND p.estado = 'confirmada'
  AND f.created < DATE_SUB(NOW(), INTERVAL ? DAY)
  AND (? = 0 OR e.camara_id = ?)
LIMIT ?
"""


def ruta_foto(ruta_proyecto: str, foto_id: int) -> str:
    """Ruta publicada de una foto (mismo esquema que `clasificadorV2.php`).

    `asegura_dir_fotos()` publica en `admin/fotos/<id>.jpg`; se prueba esa ruta y
    la variante `admin/caras_procesadas/<id>.jpg` por compatibilidad.
    """
    base = os.path.join(ruta_proyecto, "admin")
    for sub in ("fotos", "caras_procesadas"):
        p = os.path.join(base, sub, f"{int(foto_id)}.jpg")
        if os.path.isfile(p):
            return p
    return os.path.join(base, "fotos", f"{int(foto_id)}.jpg")


def candidatas(run, dias: int, local_id: int = 0, limite: int = 500) -> list[list[str]]:
    return run(SQL_CANDIDATAS, [int(dias), int(local_id), int(local_id), int(limite)])


def purgar(ruta_proyecto: str, *, dias: int = 30, local_id: int = 0,
           aplicar: bool = False, limite: int = 500, runner=None,
           log=print) -> dict:
    """Borra (o cuenta) fotos no portada de personas confirmadas y antiguas."""
    run = runner or mysql_runner(ruta_proyecto)
    db = None
    res = {"candidatas": 0, "borradas": 0, "ficheros": 0, "errores": 0}
    try:
        filas = candidatas(run, dias, local_id, limite)
    except IdentityDBError as exc:
        log(f"[retencion] error consultando candidatas: {exc}")
        res["errores"] += 1
        return res
    res["candidatas"] = len(filas)
    for fila in filas:
        try:
            foto_id = int(fila[0])
        except (IndexError, ValueError):
            continue
        path = ruta_foto(ruta_proyecto, foto_id)
        if not aplicar:
            log(f"[retencion] (dry-run) borraría foto {foto_id}: {path}")
            continue
        try:
            db = db or __import__("motor.core.identity_db", fromlist=["IdentityDB"])
            run("DELETE FROM fotos WHERE id = ? AND es_portada = 0", [foto_id])
            res["borradas"] += 1
            if os.path.isfile(path):
                try:
                    os.remove(path)
                    res["ficheros"] += 1
                except OSError:
                    pass
        except Exception as exc:  # noqa: BLE001 — una foto fallida no corta el barrido
            res["errores"] += 1
            log(f"[retencion] error con la foto {foto_id}: {exc}")
    log(f"[retencion] {'aplicado' if aplicar else 'dry-run'}: "
        f"candidatas={res['candidatas']} borradas={res['borradas']} "
        f"ficheros={res['ficheros']} errores={res['errores']}")
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Purga fotos no portada antiguas")
    ap.add_argument("--ruta", default=".")
    ap.add_argument("--dias", type=int, default=None,
                    help="antigüedad mínima en días (def. RF_AVIST_RETENCION_DIAS o 30)")
    ap.add_argument("--local-id", type=int, default=0, help="0 = todas")
    ap.add_argument("--limite", type=int, default=500)
    ap.add_argument("--apply", action="store_true", help="borra de verdad")
    args = ap.parse_args(argv)

    dias = args.dias
    if dias is None:
        from motor.core.env import get_int

        dias = get_int(args.ruta, "RF_AVIST_RETENCION_DIAS", 30)
    res = purgar(args.ruta, dias=max(1, int(dias)), local_id=args.local_id,
                 aplicar=args.apply, limite=max(1, args.limite))
    return 0 if res["errores"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
