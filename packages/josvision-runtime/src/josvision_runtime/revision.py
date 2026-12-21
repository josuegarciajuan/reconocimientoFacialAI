"""Revision cargada y huellas de codigo para detectar procesos obsoletos.

Un proceso que sirve una UI o un runtime puede seguir ejecutando codigo de una
revision anterior aunque Git ya tenga ``main`` actualizado. Para detectarlo:

* Se captura una instantanea (revision + huella de los ficheros clave) al
  ARRANCAR el proceso (``RuntimeMarker.capture()``).
* Se compara con la revision/huella actual del disco (``compare``).
* El marcador de despliegue solo debe escribirse cuando la actualizacion y sus
  comprobaciones han terminado correctamente (``write_marker`` tras exito).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

MARKER_SCHEMA = "josvision.revision-marker/1"


def file_fingerprint(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fingerprint_paths(root: str, paths: Iterable[str]) -> dict:
    """Huella sha256 de una lista de ficheros (relativos a ``root``)."""
    out = {}
    for rel in sorted(paths):
        full = os.path.join(root, rel)
        if os.path.isfile(full):
            out[rel] = file_fingerprint(full)
        elif os.path.isdir(full):
            for dirpath, _dirs, files in os.walk(full):
                for name in sorted(files):
                    fp = os.path.join(dirpath, name)
                    relp = os.path.relpath(fp, root)
                    if relp.endswith((".pyc", ".pyo")):
                        continue
                    out[relp] = file_fingerprint(fp)
    return out


def combined_fingerprint(files: dict) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(files[name].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def git_revision(root: str) -> str:
    try:
        out = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


@dataclass
class RuntimeMarker:
    revision: str
    fingerprint: str
    files: dict = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    pid: int = field(default_factory=os.getpid)
    component: str = ""

    def as_dict(self) -> dict:
        return {
            "schema": MARKER_SCHEMA, "component": self.component,
            "revision": self.revision, "fingerprint": self.fingerprint,
            "files": dict(self.files), "started_at": self.started_at,
            "started_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started_at)),
            "pid": self.pid,
        }

    @classmethod
    def capture(cls, root: str, paths: Iterable[str], component: str = "") -> "RuntimeMarker":
        files = fingerprint_paths(root, paths)
        return cls(revision=git_revision(root), fingerprint=combined_fingerprint(files),
                   files=files, component=component)

    @classmethod
    def from_dict(cls, d: dict) -> "RuntimeMarker":
        return cls(revision=str(d.get("revision") or ""),
                   fingerprint=str(d.get("fingerprint") or ""),
                   files=dict(d.get("files") or {}),
                   started_at=float(d.get("started_at") or 0.0),
                   pid=int(d.get("pid") or 0),
                   component=str(d.get("component") or ""))


def compare_loaded_vs_disk(loaded: dict, root: str, paths: Iterable[str]) -> dict:
    """Compara la instantanea cargada por el proceso con el codigo actual del disco."""
    disk_rev = git_revision(root)
    disk_files = fingerprint_paths(root, paths)
    loaded_files = dict(loaded.get("files") or {})
    changed = sorted(k for k in set(disk_files) | set(loaded_files)
                     if disk_files.get(k) != loaded_files.get(k))
    stale = bool(changed) or (disk_rev and loaded.get("revision") != disk_rev)
    return {
        "ok": not stale,
        "stale": stale,
        "loaded_revision": loaded.get("revision"),
        "disk_revision": disk_rev,
        "changed_files": changed,
        "loaded_fingerprint": loaded.get("fingerprint"),
        "disk_fingerprint": combined_fingerprint(disk_files),
        "revision_mismatch": bool(disk_rev and loaded.get("revision") != disk_rev),
        "fingerprint_mismatch": bool(changed),
    }


def write_marker(path: str, marker: dict) -> None:
    """Escritura atomica del marcador de despliegue correcto (solo tras exito)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marker, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def read_marker(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def verify_marker(path: str, root: str, paths: Iterable[str]) -> dict:
    """Comprueba que el marcador de despliegue coincide con el codigo en disco."""
    marker = read_marker(path)
    if marker is None:
        return {"ok": False, "reason": "marker_missing", "path": path}
    check = compare_loaded_vs_disk(
        {"revision": marker.get("revision"), "files": marker.get("files") or {},
         "fingerprint": marker.get("fingerprint")}, root, paths)
    check["marker"] = marker
    return check
