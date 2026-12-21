"""Revision realmente cargada por el proceso del laboratorio.

Un proceso systemd puede seguir ejecutando codigo de una revision anterior
aunque `git pull` ya haya actualizado el checkout. Para detectarlo:

* ``capture_loaded`` se ejecuta UNA VEZ al arrancar el proceso (no por peticion):
  guarda el SHA de git y la huella sha256 de los ficheros que sirven la UI.
* ``compare_loaded`` compara esa instantanea con el codigo actual en disco.

La revision anunciada por el servidor es la CARGA AL ARRANCAR, no el HEAD leido
en cada peticion.
"""
from __future__ import annotations

import hashlib
import json
import os
import time

LAB_FILES = (
    "labs/josvision/src/josvision_lab/labui/catalog.py",
    "labs/josvision/src/josvision_lab/labui/ui.py",
    "labs/josvision/src/josvision_lab/labui/bench.js",
    "labs/josvision/src/josvision_lab/labui/store.py",
    "labs/josvision/src/josvision_lab/labui/server.py",
    "labs/josvision/src/josvision_lab/realtime.py",
    "labs/josvision/src/josvision_lab/versioning.py",
)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _git_head(root: str) -> str:
    head = os.path.join(root, ".git", "HEAD")
    try:
        with open(head, encoding="utf-8") as fh:
            value = fh.read().strip()
    except OSError:
        return ""
    if value.startswith("ref: "):
        ref = value[5:].strip()
        for base in (os.path.join(root, ".git"),):
            p = os.path.join(base, ref)
            if os.path.isfile(p):
                try:
                    return open(p, encoding="utf-8").read().strip()
                except OSError:
                    return ""
        # worktree: el HEAD real esta en el gitdir enlazado
        try:
            with open(os.path.join(root, ".git"), encoding="utf-8") as fh:
                line = fh.read().strip()
            if line.startswith("gitdir:"):
                gitdir = line.split(":", 1)[1].strip()
                if not os.path.isabs(gitdir):
                    gitdir = os.path.abspath(os.path.join(root, gitdir))
                common = os.path.join(gitdir, "commondir")
                if os.path.isfile(common):
                    common_dir = open(common, encoding="utf-8").read().strip()
                    if not os.path.isabs(common_dir):
                        common_dir = os.path.abspath(os.path.join(gitdir, common_dir))
                else:
                    common_dir = gitdir
                p = os.path.join(common_dir, ref)
                if os.path.isfile(p):
                    return open(p, encoding="utf-8").read().strip()
        except OSError:
            pass
        return ""
    return value


def fingerprint_files(root: str, files=LAB_FILES) -> dict:
    out = {}
    for rel in files:
        path = os.path.join(root, rel)
        if os.path.isfile(path):
            out[rel] = sha256_file(path)
    return out


def combined(files: dict) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode())
        h.update(b"\0")
        h.update(files[name].encode())
        h.update(b"\n")
    return h.hexdigest()


def capture_loaded(root: str | None, *, now: float | None = None) -> dict:
    root = os.path.abspath(root) if root else None
    files = fingerprint_files(root) if root else {}
    return {
        "schema": "josvision.labui-loaded/1",
        "revision": _git_head(root) if root else "",
        "fingerprint": combined(files),
        "files": files,
        "pid": os.getpid(),
        "started_at": round(now if now is not None else time.time(), 3),
    }


def compare_loaded(loaded: dict, root: str | None) -> dict:
    """Compara la instantanea cargada por el proceso con el disco actual."""
    if not root:
        return {"ok": True, "stale": False, "reason": "sin_repo_root",
                "loaded_revision": (loaded or {}).get("revision"), "disk_revision": "",
                "changed_files": [], "fingerprint_mismatch": False, "revision_mismatch": False}
    disk_files = fingerprint_files(root)
    loaded_files = dict((loaded or {}).get("files") or {})
    changed = sorted(k for k in set(disk_files) | set(loaded_files)
                     if disk_files.get(k) != loaded_files.get(k))
    disk_rev = _git_head(root)
    loaded_rev = (loaded or {}).get("revision") or ""
    rev_mismatch = bool(disk_rev and loaded_rev != disk_rev)
    fp_mismatch = bool(changed)
    # El proceso esta OBSOLETO cuando el codigo del componente cambio en disco.
    # Que HEAD avance sin tocar esos ficheros no obliga a reiniciar el proceso.
    stale = fp_mismatch
    return {
        "ok": not stale, "stale": stale,
        "loaded_revision": loaded_rev, "disk_revision": disk_rev,
        "changed_files": changed,
        "revision_mismatch": rev_mismatch, "fingerprint_mismatch": fp_mismatch,
        "loaded_fingerprint": (loaded or {}).get("fingerprint"),
        "disk_fingerprint": combined(disk_files),
    }


def parse_status_revision(status: dict) -> dict:
    """Extrae la revision cargada de la respuesta de /api/status."""
    env = (status or {}).get("env") or {}
    loaded = env.get("loaded") or {}
    return {
        "revision": loaded.get("revision") or "",
        "fingerprint": loaded.get("fingerprint") or "",
        "files": loaded.get("files") or {},
        "stale": bool((env.get("loaded_check") or {}).get("stale")),
        "started_at": loaded.get("started_at"),
    }


def to_json(marker: dict) -> str:
    return json.dumps(marker, ensure_ascii=False, sort_keys=True)
