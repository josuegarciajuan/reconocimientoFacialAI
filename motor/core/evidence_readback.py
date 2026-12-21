"""Verificacion por lectura de la evidencia definitiva (V4.4 U02.05, V4.6 F09,
V4.7 B04).

No basta con confiar en `best_photo.persisted` o en el contador de escritura:
se lee el archivo realmente almacenado y se comprueba que es el seleccionado
(foto_id/sidecar/hash/bytes/dimensiones/version). Solo lectura; nunca modifica
archivos.

V4.7 B04: la ingesta (`clasificadorV2.php`) MUEVE el JPEG original de
`motor/photo_evidence/<local>/<cam>/<corr>.jpg` a
`admin/fotos_originales/<fotos.id>.jpg` (y su sidecar junto a el). El readback
acepta la ubicacion final correcta (resuelta por el indice de ingesta
`motor/photo_evidence/final_index.json`) y no produce falsos `jpeg_ausente`
por la carrera con la ingesta.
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


def final_index_path(root: str) -> str:
    return os.path.join(str(root), "motor", "photo_evidence",
                        "final_index.json")


def find_final_evidence(root: str, foto_id):
    """Resuelve la ubicacion final (post-ingesta) de una evidencia.

    Devuelve ``(jpeg_path, sidecar_path, info)`` o ``None``. Lee el indice
    acotado que mantiene la ingesta PHP; nunca lanza.
    """
    try:
        idx = final_index_path(root)
        if not os.path.isfile(idx):
            return None
        with open(idx, encoding="utf-8") as fh:
            data = json.load(fh)
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            return None
        info = entries.get(str(foto_id))
        if not isinstance(info, dict):
            return None
        rel = str(info.get("path") or "")
        if not rel:
            return None
        jpg = rel if os.path.isabs(rel) else os.path.join(str(root), rel)
        if not os.path.isfile(jpg):
            return None
        sc = jpg + ".json"
        return (jpg, (sc if os.path.isfile(sc) else None), info)
    except (OSError, ValueError, TypeError):
        return None


def jpeg_dimensions_bytes(data: bytes) -> tuple[int, int] | None:
    """Ancho/alto de un JPEG desde sus bytes (cabeceras SOF). Sin dependencias."""
    try:
        data = data or b""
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
    except (struct.error, ValueError, IndexError):
        return None


def _jpeg_dimensions(path: str) -> tuple[int, int] | None:
    """Ancho/alto del JPEG leyendo cabeceras SOF (sin dependencias)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(65536)
        return jpeg_dimensions_bytes(data)
    except OSError:
        return None


def readback_evidence(root: str, local, cam, foto_id, *,
                      sidecar_path: str | None = None,
                      expected_sha256: str | None = None,
                      expected_min_bytes: int = 1,
                      expected_dimensions=None,
                      final_path: str | None = None,
                      final_sidecar_path: str | None = None,
                      require_sidecar: bool = False) -> dict:
    """Lee la evidencia definitiva y verifica su correspondencia.

    Acepta la ubicacion de staging o la final (post-ingesta). Devuelve dict
    con: path, location, exists, size, sha256, checksum_ok, dimensions_ok,
    sidecar_ok, sidecar_foto_id, sidecar_version, dimensions, reason, ok.
    Nunca lanza.
    """
    out = {"path": evidence_path(root, local, cam, foto_id),
           "location": "staging", "exists": False, "size": 0,
           "sha256": None, "checksum_ok": None, "dimensions_ok": None,
           "sidecar_ok": None, "sidecar_foto_id": None,
           "sidecar_version": None, "dimensions": None, "reason": "",
           "ok": False}
    try:
        p = out["path"]
        sc_auto = None
        if not os.path.isfile(p):
            # Resolver ubicacion final (post-ingesta).
            fin = None
            if final_path:
                fp = final_path if os.path.isabs(final_path) else os.path.join(
                    str(root), final_path)
                if os.path.isfile(fp):
                    sc = final_sidecar_path or (fp + ".json")
                    fin = (fp, (sc if os.path.isfile(sc) else None), {})
            if fin is None:
                fin = find_final_evidence(str(root), foto_id)
            if fin is not None:
                p, sc_auto, _info = fin
                out["path"] = p
                out["location"] = "final"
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
            if not out["checksum_ok"]:
                out["reason"] = out["reason"] or "sha256_no_coincide"
        dims = _jpeg_dimensions(p)
        if dims is not None:
            out["dimensions"] = {"width": dims[0], "height": dims[1]}
        if expected_dimensions is not None:
            try:
                ew, eh = int(expected_dimensions[0]), int(expected_dimensions[1])
                out["dimensions_ok"] = bool(
                    dims is not None and dims[0] == ew and dims[1] == eh)
            except (TypeError, ValueError, IndexError):
                out["dimensions_ok"] = False
            if not out["dimensions_ok"]:
                out["reason"] = out["reason"] or "dimensiones_no_coinciden"
        # Sidecar: el indicado, o el adyacente al JPEG (staging o final).
        sc_path = sidecar_path
        if sc_path is None:
            sc_path = sc_auto
        if sc_path is None:
            cand = p + ".json"
            if os.path.isfile(cand):
                sc_path = cand
        if sc_path is None and require_sidecar:
            out["sidecar_ok"] = False
            out["reason"] = out["reason"] or "sidecar_ausente"
        elif sc_path is not None:
            if not os.path.isfile(sc_path):
                out["sidecar_ok"] = False
                out["reason"] = out["reason"] or "sidecar_ausente"
            else:
                try:
                    with open(sc_path, encoding="utf-8") as fh:
                        sc = json.load(fh)
                    out["sidecar_foto_id"] = sc.get("foto_id")
                    out["sidecar_version"] = sc.get("evidence_version")
                    ok_sc = (str(sc.get("foto_id")) == str(foto_id)
                             or str(sc.get("identificador_unico")) == str(foto_id))
                    # Dimensiones/version declaradas por el sidecar, si existen.
                    for wk, hk in (("width", "height"), ("ancho", "alto")):
                        if sc.get(wk) is not None and sc.get(hk) is not None \
                                and dims is not None:
                            try:
                                ok_sc = ok_sc and (
                                    int(sc.get(wk)) == dims[0]
                                    and int(sc.get(hk)) == dims[1])
                            except (TypeError, ValueError):
                                ok_sc = False
                    if isinstance(sc.get("dimensions"), dict) and dims is not None:
                        try:
                            ok_sc = ok_sc and (
                                int(sc["dimensions"].get("width")) == dims[0]
                                and int(sc["dimensions"].get("height")) == dims[1])
                        except (TypeError, ValueError):
                            ok_sc = False
                    # V4.7 B04: un width/height declarado como null es
                    # incoherente (si no se conocen, la clave no se escribe).
                    if "width" in sc and sc.get("width") is None:
                        ok_sc = False
                    if "height" in sc and sc.get("height") is None:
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
        if expected_dimensions is not None:
            checks.append(bool(out["dimensions_ok"]))
        if out["sidecar_ok"] is not None:
            checks.append(bool(out["sidecar_ok"]))
        out["ok"] = all(checks) and not out["reason"]
        if not out["ok"] and not out["reason"]:
            out["reason"] = "verificacion_fallida"
        return out
    except Exception:  # noqa: BLE001
        out["reason"] = "excepcion_lectura"
        return out
