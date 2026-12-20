"""Huella reproducible del paquete (para demostrar «cero cambios» durante la prueba de extensión)."""
from __future__ import annotations

import hashlib
import os


def tree_fingerprint(pkg_dir: str) -> dict:
    """sha256 sobre (ruta relativa, contenido) de todos los .py del paquete, en orden."""
    h, files = hashlib.sha256(), []
    for root, dirs, names in os.walk(pkg_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for n in sorted(names):
            if n.endswith(".py") or n == "py.typed":
                p = os.path.join(root, n)
                rel = os.path.relpath(p, pkg_dir).replace(os.sep, "/")
                data = open(p, "rb").read()
                h.update(rel.encode() + b"\0" + data + b"\0")
                files.append(rel)
    return {"sha256": h.hexdigest(), "files": len(files), "dir": pkg_dir}


def file_sha256(path: str) -> str:
    return hashlib.sha256(open(path, "rb").read()).hexdigest()
