#!/usr/bin/env python3
"""Consolida la bandeja de revisión existente en tarjetas por identidad.

Escanea `motor/revision/<local>/<cam>/*.jpg` y agrupa los crops por proximidad
temporal y cámara (sin embeddings, porque los pendientes no los guardan). El
resultado es un índice `motor/revision_index/<local>.json` que `revision.py`
usa para listar una sola tarjeta por grupo.

Por defecto **no escribe nada** (`--dry-run`). Con `--apply` escribe el índice,
pero nunca borra imágenes.

Uso:
    motor/venv/bin/python -m motor.consolidar_revision --local 1
    motor/venv/bin/python -m motor.consolidar_revision --local 1 --apply
    motor/venv/bin/python -m motor.consolidar_revision --local 1 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from motor.core.review_store import ReviewStore  # noqa: E402

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _imagenes(base: str) -> list[tuple[str, str, float, int]]:
    """[(cam, file, mtime, size)] de los pendientes del local."""
    out: list[tuple[str, str, float, int]] = []
    if not os.path.isdir(base):
        return out
    for cam in sorted(os.listdir(base)):
        cam_dir = os.path.join(base, cam)
        if not os.path.isdir(cam_dir):
            continue
        for f in sorted(os.listdir(cam_dir)):
            if not f.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            p = os.path.join(cam_dir, f)
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
            out.append((cam, f, float(st.st_mtime), int(st.st_size)))
    out.sort(key=lambda t: (t[0], t[2]))
    return out


def _grupos(imagenes, window_s: float) -> list[list[tuple]]:
    """Agrupa por cámara y proximidad temporal (gap <= window_s)."""
    grupos: list[list[tuple]] = []
    for cam_file in imagenes:
        cam, _f, ts, _sz = cam_file
        if grupos:
            prev = grupos[-1][-1]
            if prev[0] == cam and (ts - prev[2]) <= window_s:
                grupos[-1].append(cam_file)
                continue
        grupos.append([cam_file])
    return grupos


def consolidar(local: str, ruta: str, *, window_s: float, apply: bool) -> dict:
    base = os.path.join(ruta, "motor", "revision", local)
    imagenes = _imagenes(base)
    grupos = _grupos(imagenes, window_s)

    if apply:
        index_path = os.path.join(ruta, "motor", "revision_index", f"{local}.json")
    else:
        fd, index_path = tempfile.mkstemp(prefix="rf_review_", suffix=".json")
        os.close(fd)
        os.unlink(index_path)

    store = ReviewStore(index_path)
    for gi, grupo in enumerate(grupos):
        cam_grupo = grupo[0][0]
        for cam, f, ts, _sz in grupo:
            store.upsert({
                "local_id": int(local),
                "camera_id": cam,
                "file": f,
                "ts": ts,
                "quality": 0.0,
                "reason": "uncertain",
                # Clave de grupo: todos los crops de la misma presencia comparten
                # tarjeta aunque no haya embeddings (los pendientes no los guardan).
                "fingerprint": f"grp:{cam_grupo}:{gi}",
            })

    st = store.stats(int(local))
    items = store.list_pending(int(local))
    preview = [
        {
            "review_id": it.review_id,
            "appearances": it.appearances,
            "cameras": it.cameras,
            "best": f"{it.best_cam}/{it.best_file}",
        }
        for it in items[:10]
    ]
    resumen = {
        "local": local,
        "apply": apply,
        "files": len(imagenes),
        "groups": len(grupos),
        "items": st["items"],
        "appearances": st["appearances"],
        "hidden_duplicates": max(0, len(imagenes) - st["items"]),
        "preview": preview,
        "index": index_path if apply else None,
    }
    if not apply:
        try:
            os.unlink(index_path)
        except OSError:
            pass
    return resumen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Consolida la bandeja de revisión")
    ap.add_argument("--local", required=True)
    ap.add_argument("--ruta", default=PROYECTO)
    ap.add_argument("--window-s", type=float, default=20.0)
    ap.add_argument("--apply", action="store_true", help="escribe el índice (no borra nada)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not args.local.isdigit():
        print("error: --local debe ser numérico", file=sys.stderr)
        return 2

    resumen = consolidar(args.local, args.ruta, window_s=args.window_s, apply=args.apply)
    if args.json:
        print(json.dumps(resumen, ensure_ascii=False))
    else:
        print(f"local {resumen['local']}: {resumen['files']} ficheros -> "
              f"{resumen['items']} tarjetas ({resumen['hidden_duplicates']} duplicados ocultos)")
        for p in resumen["preview"]:
            print(f"  {p['review_id']} x{p['appearances']} {p['cameras']} -> {p['best']}")
        if not args.apply:
            print("(dry-run: no se ha escrito nada; usa --apply para fijar el índice)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
