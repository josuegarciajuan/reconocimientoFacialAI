#!/usr/bin/env python3
"""Purga acotada del backlog del motor (vídeos pendientes y colas de revisión).

**Destructiva**: elimina solo datos de trabajo no confirmados, nunca personas,
galería (`face_enc_v2`), fotos, estancias ni cruces confirmados.

Flujo seguro:

1. `--dry-run` (por defecto) calcula un **manifiesto** y su identificador.
2. `--apply --confirm <id>` vuelve a calcular el manifiesto; si cambió, aborta.
3. Verifica que no haya escritores del motor vivos antes de borrar.

Uso:
    motor/venv/bin/python motor/purge_backlog.py --local 1
    motor/venv/bin/python motor/purge_backlog.py --local 1 --json
    motor/venv/bin/python motor/purge_backlog.py --local 1 --apply --confirm <id>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys

PROYECTO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HERMANOS = ("guarda_movimientosV3.py", "procesa_video.py", "clasificador.py",
            "motor.stream_runner")


# ---------------------------------------------------------------------------
# Inventario
# ---------------------------------------------------------------------------

def _walk(base: str) -> list[str]:
    out: list[str] = []
    if not os.path.isdir(base):
        return out
    for root, _dirs, files in os.walk(base):
        for f in files:
            out.append(os.path.join(root, f))
    return out


def _size(paths) -> int:
    total = 0
    for p in paths:
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


def _videos(root: str, local: str) -> list[str]:
    base = os.path.join(root, "motor", "videos", str(local))
    return [p for p in _walk(base) if p.endswith((".mp4", ".tmp"))]


def _aux_markers(root: str, videos: list[str]) -> list[str]:
    aux = os.path.join(root, "aux")
    if not os.path.isdir(aux):
        return []
    stems = []
    for v in videos:
        name = os.path.basename(v)
        stems.append(os.path.splitext(name)[0])
    out = []
    for f in _walk(aux):
        base = os.path.basename(f)
        if any(stem and stem in base for stem in stems):
            out.append(f)
    return out


def scan(root: str, local: str, *, db_ids=None) -> dict:
    """Inventario de lo que se borraría y de lo que se conserva."""
    videos = _videos(root, local)
    aux = _aux_markers(root, videos)
    categorias = {
        "videos": videos,
        "aux_markers": aux,
        "sinclasificar": _walk(os.path.join(root, "motor", "caras", "sinclasificar", str(local))),
        "revision": _walk(os.path.join(root, "motor", "revision", str(local))),
        "revision_cuerpos": _walk(os.path.join(root, "motor", "revision_cuerpos", str(local))),
        "stream_spool": _walk(os.path.join(root, "motor", "stream_spool", "pending", str(local))),
    }
    index = os.path.join(root, "motor", "revision_index", f"{local}.json")
    categorias["revision_index"] = [index] if os.path.isfile(index) else []

    ids = sorted(int(x) for x in (db_ids(local) if db_ids else []))

    payload = {
        "host": socket.gethostname(),
        "local": str(local),
        "root": os.path.abspath(root),
        "files": {k: {"count": len(v), "bytes": _size(v)} for k, v in categorias.items()},
        "db_videos": ids,
    }
    manifest_id = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:24]

    conserva = {
        "face_enc_v2": os.path.isdir(os.path.join(root, "motor", "bbdd_reconocimiento",
                                                  str(local), "face_enc_v2")),
        "caras_album": os.path.isdir(os.path.join(root, "motor", "caras", str(local))),
        "portraits": os.path.isdir(os.path.join(root, "motor", "portraits", str(local))),
    }
    return {
        "manifest_id": manifest_id,
        "payload": payload,
        "categorias": {k: {"count": len(v), "bytes": _size(v),
                           "sample": [os.path.relpath(p, root) for p in v[:5]]}
                       for k, v in categorias.items()},
        "paths": categorias,
        "conserva": conserva,
    }


# ---------------------------------------------------------------------------
# BD (solo borra `videos` sin estancia; nunca identidades)
# ---------------------------------------------------------------------------

def _env(root: str) -> dict:
    vals = {}
    path = os.path.join(root, ".env")
    if not os.path.isfile(path):
        return vals
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def _mysql(root: str, sql: str, *, database: str | None = None) -> str:
    env = _env(root)
    user = env.get("RF_DB_USER") or ""
    password = env.get("RF_DB_PASS") or ""
    name = database or env.get("RF_DB_NAME") or ""
    if not user or not name:
        raise RuntimeError("faltan credenciales RF_DB_* en .env")
    cmd = ["mysql", f"-u{user}", "-N", "-B"]
    if password:
        cmd.append(f"-p{password}")
    cmd += [name, "-e", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"mysql falló: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def db_orphan_video_ids(root: str, local: str) -> list[int]:
    sql = (
        "SELECT v.id FROM videos v WHERE v.local_id=%d AND NOT EXISTS ("
        "SELECT 1 FROM estancias e WHERE e.camara_id=v.camara_id "
        "AND e.fecha_ini <= COALESCE(v.fecha_fin, v.fecha_ini) "
        "AND e.fecha_fin >= v.fecha_ini)" % int(local)
    )
    out = _mysql(root, sql).splitlines()
    return [int(x) for x in out if x.strip().isdigit()]


def db_delete_videos(root: str, ids: list[int]) -> int:
    if not ids:
        return 0
    lista = ",".join(str(int(i)) for i in ids)
    _mysql(root, f"START TRANSACTION; DELETE FROM videos WHERE id IN ({lista}); COMMIT;")
    return len(ids)


# ---------------------------------------------------------------------------
# Ejecución
# ---------------------------------------------------------------------------

def _writers_running() -> bool:
    for pat in HERMANOS:
        try:
            r = subprocess.run(["pgrep", "-f", f"[{pat[0]}]{pat[1:]}"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                return True
        except (subprocess.SubprocessError, OSError):
            continue
    return False


def _safe_rmtree(path: str, root: str) -> bool:
    p = os.path.abspath(path)
    if not p.startswith(os.path.abspath(root) + os.sep):
        return False
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
        return True
    return False


def apply(root: str, local: str, confirm: str, *, db_ids=None, db_delete=None,
          writers_running=None) -> dict:
    writers_running = writers_running or _writers_running
    if writers_running():
        return {"ok": False, "error": "hay escritores del motor activos; detén el motor antes de purgar"}

    actual = scan(root, local, db_ids=db_ids)
    if actual["manifest_id"] != confirm:
        return {
            "ok": False,
            "error": "el manifiesto cambió desde el dry-run; vuelve a revisarlo",
            "esperado": actual["manifest_id"],
        }

    borrado = {"files": 0, "videos_bd": 0}
    for p in actual["paths"]["videos"] + actual["paths"]["aux_markers"]:
        try:
            os.remove(p)
            borrado["files"] += 1
        except OSError:
            pass
    for cat in ("sinclasificar", "revision", "revision_cuerpos", "stream_spool"):
        base = os.path.join(root, "motor", {
            "sinclasificar": os.path.join("caras", "sinclasificar"),
            "revision": "revision",
            "revision_cuerpos": "revision_cuerpos",
            "stream_spool": os.path.join("stream_spool", "pending"),
        }[cat], str(local))
        if os.path.isdir(base):
            borrado["files"] += len(_walk(base))
            _safe_rmtree(base, root)
    for p in actual["paths"]["revision_index"]:
        try:
            os.remove(p)
            borrado["files"] += 1
        except OSError:
            pass

    ids = actual["payload"]["db_videos"]
    if ids and db_delete is not None:
        borrado["videos_bd"] = db_delete(root, ids)
    return {"ok": True, "manifest_id": confirm, "borrado": borrado,
            "conserva": actual["conserva"]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Purga acotada del backlog del motor")
    ap.add_argument("--local", required=True)
    ap.add_argument("--ruta", default=PROYECTO)
    ap.add_argument("--no-db", action="store_true", help="no consultar ni borrar en BD")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", default="", help="manifest_id mostrado por el dry-run")
    args = ap.parse_args(argv)

    if not args.local.isdigit():
        print("error: --local debe ser numérico", file=sys.stderr)
        return 2

    ids_fn = None if args.no_db else (lambda loc: db_orphan_video_ids(args.ruta, loc))
    del_fn = None if args.no_db else db_delete_videos

    if args.apply:
        if not args.confirm:
            print("error: --apply requiere --confirm <manifest_id>", file=sys.stderr)
            return 2
        res = apply(args.ruta, args.local, args.confirm, db_ids=ids_fn, db_delete=del_fn)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json
              else ("OK" if res.get("ok") else f"ERROR: {res.get('error')}"))
        return 0 if res.get("ok") else 1

    res = scan(args.ruta, args.local, db_ids=ids_fn)
    if args.json:
        print(json.dumps({"manifest_id": res["manifest_id"], **res["payload"],
                          "categorias": res["categorias"], "conserva": res["conserva"]},
                         ensure_ascii=False))
        return 0
    print(f"local {args.local} ({res['payload']['host']})")
    total_f = total_b = 0
    for k, v in res["categorias"].items():
        total_f += v["count"]
        total_b += v["bytes"]
        print(f"  {k:18s} {v['count']:6d} ficheros  {v['bytes']/1024/1024:8.1f} MiB")
    print(f"  {'videos(BD)':18s} {len(res['payload']['db_videos']):6d} filas")
    print(f"  TOTAL {total_f} ficheros, {total_b/1024/1024:.1f} MiB")
    if res["categorias"]["videos"]["sample"]:
        print("  ejemplo vídeos:", ", ".join(res["categorias"]["videos"]["sample"][:3]))
    print(f"\nMANIFEST_ID={res['manifest_id']}")
    print("No se ha borrado nada. Para aplicar:")
    print(f"  motor/venv/bin/python motor/purge_backlog.py --local {args.local} "
          f"--apply --confirm {res['manifest_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
