"""Verificacion por lectura de la evidencia definitiva (V4.4 U02.05, V4.6 F09).

No basta con confiar en `best_photo.persisted` o en el contador de escritura:
se lee el archivo realmente almacenado y se comprueba que es el seleccionado
(foto_id/sidecar/hash/bytes/dimensiones/version). Solo lectura; nunca modifica
archivos.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct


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


def _jpeg_dimensions(path: str) -> tuple[int, int] | None:
    """Ancho/alto del JPEG leyendo cabeceras SOF (sin dependencias)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(65536)
        if len(data) < 4 or data[:2] != b"\xff\xd8":
            return None
        i = 2
        n = len(data)
        while i + 3 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if i + 3 >= n:
                break
            seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
            if seglen < 2:
                return None
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 9 > n:
                    return None
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return (int(w), int(h))
            i += 2 + seglen
        return None
    except (OSError, struct.error, ValueError):
        return None


def readback_evidence(root: str, local, cam, foto_id, *,
                      sidecar_path: str | None = None,
                      expected_sha256: str | None = None,
                      expected_min_bytes: int = 1) -> dict:
    """Lee la evidencia definitiva y verifica su correspondencia.

    Devuelve dict con: path, exists, size, sha256, checksum_ok, sidecar_ok,
    sidecar_foto_id, sidecar_version, dimensions, reason, ok (bool).
    Nunca lanza.
    """
    out = {"path": evidence_path(root, local, cam, foto_id),
           "exists": False, "size": 0, "sha256": None,
           "checksum_ok": None, "sidecar_ok": None,
           "sidecar_foto_id": None, "sidecar_version": None,
           "dimensions": None, "reason": "", "ok": False}
    try:
        p = out["path"]
        if not os.path.isfile(p):
            out["reason"] = "jpeg_ausente"
            return out
        out["exists"] = True
        out["size"] = int(os.path.getsize(p))
        if out["size"] < int(expected_min_bytes or 1):
            out["reason"] = "jpeg_vacio"
        out["sha256"] = _sha256_file(p)
        if expected_sha256 is not None:
            out["checksum_ok"] = (out["sha256"] == str(expected_sha256))
        dims = _jpeg_dimensions(p)
        if dims is not None:
            out["dimensions"] = {"width": dims[0], "height": dims[1]}
        if sidecar_path is not None:
            if not os.path.isfile(sidecar_path):
                out["sidecar_ok"] = False
                out["reason"] = out["reason"] or "sidecar_ausente"
            else:
                try:
                    with open(sidecar_path, encoding="utf-8") as fh:
                        sc = json.load(fh)
                    out["sidecar_foto_id"] = sc.get("foto_id")
                    out["sidecar_version"] = sc.get("evidence_version")
                    ok_sc = (str(sc.get("foto_id")) == str(foto_id))
                    # Dimensiones/version declaradas por el sidecar, si existen.
                    for wk, hk in (("width", "height"), ("ancho", "alto")):
                        if sc.get(wk) and sc.get(hk) and dims is not None:
                            try:
                                ok_sc = ok_sc and (
                                    int(sc.get(wk)) == dims[0]
                                    and int(sc.get(hk)) == dims[1])
                            except (TypeError, ValueError):
                                ok_sc = False
                    if sc.get("dimensions") and isinstance(
                            sc.get("dimensions"), dict) and dims is not None:
                        try:
                            ok_sc = ok_sc and (
                                int(sc["dimensions"].get("width")) == dims[0]
                                and int(sc["dimensions"].get("height")) == dims[1])
                        except (TypeError, ValueError):
                            ok_sc = False
                    out["sidecar_ok"] = bool(ok_sc)
                    if not out["sidecar_ok"]:
                        out["reason"] = out["reason"] or "sidecar_incoherente"
                except Exception:  # noqa: BLE001
                    out["sidecar_ok"] = False
                    out["reason"] = out["reason"] or "sidecar_ilegible"
        checks = [out["exists"], out["size"] >= int(expected_min_bytes or 1)]
        if expected_sha256 is not None:
            checks.append(bool(out["checksum_ok"]))
        if sidecar_path is not None:
            checks.append(bool(out["sidecar_ok"]))
        out["ok"] = all(checks) and not out["reason"]
        if not out["ok"] and not out["reason"]:
            out["reason"] = "verificacion_fallida"
        return out
    except Exception:  # noqa: BLE001
        out["reason"] = "excepcion_lectura"
        return out
