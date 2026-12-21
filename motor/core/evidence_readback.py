"""Verificacion por lectura de la evidencia definitiva (V4.4 U02.05).

No basta con confiar en `best_photo.persisted` o en el contador de escritura:
se lee el archivo realmente almacenado y se comprueba que es el seleccionado
(foto_id/sidecar/hash). Solo lectura; nunca modifica archivos.
"""
from __future__ import annotations

import hashlib
import json
import os


def _sha256_file(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def evidence_path(root: str, local, cam, foto_id) -> str:
    return os.path.join(str(root), "motor", "photo_evidence",
                        str(local), str(cam), f"{foto_id}.jpg")


def readback_evidence(root: str, local, cam, foto_id, *,
                      sidecar_path: str | None = None,
                      expected_sha256: str | None = None) -> dict:
    """Lee la evidencia definitiva y verifica su correspondencia.

    Devuelve dict con: exists, size, sha256, checksum_ok, sidecar_ok,
    sidecar_foto_id, ok (bool). Nunca lanza.
    """
    out = {"path": evidence_path(root, local, cam, foto_id),
           "exists": False, "size": 0, "sha256": None,
           "checksum_ok": None, "sidecar_ok": None,
           "sidecar_foto_id": None, "ok": False}
    try:
        p = out["path"]
        if not os.path.isfile(p):
            return out
        out["exists"] = True
        out["size"] = int(os.path.getsize(p))
        out["sha256"] = _sha256_file(p)
        if expected_sha256 is not None:
            out["checksum_ok"] = (out["sha256"] == str(expected_sha256))
        if sidecar_path is not None and os.path.isfile(sidecar_path):
            try:
                with open(sidecar_path, encoding="utf-8") as fh:
                    sc = json.load(fh)
                out["sidecar_foto_id"] = sc.get("foto_id")
                out["sidecar_ok"] = (str(sc.get("foto_id")) == str(foto_id))
            except Exception:  # noqa: BLE001
                out["sidecar_ok"] = False
        checks = [out["exists"], out["size"] > 0]
        if expected_sha256 is not None:
            checks.append(bool(out["checksum_ok"]))
        if sidecar_path is not None:
            checks.append(bool(out["sidecar_ok"]))
        out["ok"] = all(checks)
        return out
    except Exception:  # noqa: BLE001
        return out
