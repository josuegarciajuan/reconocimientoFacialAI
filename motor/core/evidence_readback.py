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
import time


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
                      retries: int = 0, retry_delay_s: float = 0.05,
                      **kwargs) -> dict:
    """V4.9: lectura con reintento acotado para carreras transitorias.

    La ingesta PHP mueve staging→final y escribe el sidecar de forma atómica;
    durante esa ventana una lectura puede ver temporalmente el JPEG ausente o
    el sidecar aún no publicado. Se reintenta un número ACOTADO de veces y,
    si el fallo persiste, se devuelve el fallo definitivo con datos concretos
    (nunca se oculta). ``attempts`` expone cuántos intentos hubo.
    """
    attempts = max(1, int(retries) + 1)
    last = {"ok": False, "reason": "sin_intento", "attempts": 0}
    for i in range(attempts):
        last = _readback_once(root, local, cam, foto_id, **kwargs)
        last["attempts"] = i + 1
        if last.get("ok"):
            return last
        if i + 1 < attempts:
            time.sleep(max(0.0, float(retry_delay_s)))
    return last


def _readback_once(root: str, local, cam, foto_id, *,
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
           "correlation_id": str(foto_id), "final_info": None,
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
                out["final_info"] = dict(_info or {})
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
                    # V4.9: manifest del sidecar (sha256/bytes) contra el JPEG
                    # realmente almacenado. Solo si el sidecar los declara.
                    if sc.get("sha256"):
                        ok_sc = ok_sc and (
                            str(sc.get("sha256")).lower()
                            == str(out.get("sha256") or "").lower())
                    if sc.get("bytes") is not None:
                        try:
                            ok_sc = ok_sc and (
                                int(sc.get("bytes")) == int(out.get("size") or 0))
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


# ===========================================================================
# V4.8 C03: sidecars huerfanos antiguos (.jpg.json sin JPEG asociado)
# ===========================================================================

def scan_orphan_sidecars(root: str) -> list[str]:
    """Lista los `.jpg.json` de motor/photo_evidence SIN `.jpg` asociado.

    Solo lectura. No toca JPEG reales ni sidecars con pareja; los sidecars
    referenciados por `final_index.json` ya no viven en staging, pero se
    comprueba igualmente su ruta final para no archivar nada referenciado.
    """
    base = os.path.join(str(root), "motor", "photo_evidence")
    out: list[str] = []
    if not os.path.isdir(base):
        return out
    referenced: set[str] = set()
    try:
        with open(final_index_path(root), encoding="utf-8") as fh:
            data = json.load(fh)
        for ent in (data.get("entries") or {}).values():
            p = ent.get("path")
            if p:
                referenced.add(os.path.normpath(os.path.join(str(root), p)))
    except Exception:  # noqa: BLE001
        pass
    for dirpath, _dirs, files in os.walk(base):
        if os.path.basename(dirpath) == "photo_evidence_archive":
            continue
        for name in files:
            if not name.endswith(".jpg.json"):
                continue
            sc = os.path.join(dirpath, name)
            jpg = sc[:-len(".json")]
            if os.path.isfile(jpg):
                continue
            if os.path.normpath(jpg) in referenced:
                continue
            out.append(sc)
    return sorted(out)


def archive_orphan_sidecars(root: str, *, apply: bool = False,
                            archive_root: str | None = None,
                            stamp: str | None = None) -> dict:
    """Archiva de forma segura y trazable los sidecars huerfanos.

    - NUNCA borra evidencia: MUEVE cada `.jpg.json` huerfano a
      `motor/photo_evidence_archive/<stamp>/<ruta relativa>`.
    - NUNCA toca JPEG reales ni sidecars con JPEG pareja.
    - Escribe `manifest.json` con la lista (ruta, bytes, sha256, destino), los
      totales y el instante; contabilidad completa para auditoria.
    - `apply=False` hace solo el recuento (dry-run).
    """
    base = os.path.join(str(root), "motor", "photo_evidence")
    orphans = scan_orphan_sidecars(root)
    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest_base = archive_root or os.path.join(
        str(root), "motor", "photo_evidence_archive", stamp)
    report = {
        "root": str(root), "apply": bool(apply), "stamp": stamp,
        "archive_dir": dest_base, "orphans": len(orphans),
        "moved": 0, "bytes": 0, "errors": [], "entries": [],
    }
    if not apply or not orphans:
        report["entries"] = [os.path.relpath(p, str(root)) for p in orphans]
        return report
    os.makedirs(dest_base, exist_ok=True)
    manifest_path = os.path.join(dest_base, "manifest.json")
    for sc in orphans:
        rel = os.path.relpath(sc, base)
        dst = os.path.join(dest_base, rel)
        entry = {"rel": os.path.relpath(sc, str(root)),
                 "dest": os.path.relpath(dst, str(root)),
                 "bytes": 0, "sha256": None, "ok": False}
        try:
            entry["bytes"] = os.path.getsize(sc)
            entry["sha256"] = _sha256_file(sc)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                dst = dst + ".dup"
            os.replace(sc, dst)
            entry["dest"] = os.path.relpath(dst, str(root))
            entry["ok"] = True
            report["moved"] += 1
            report["bytes"] += entry["bytes"]
        except OSError as exc:
            report["errors"].append(f"{rel}: {exc}")
        report["entries"].append(entry)
    # Manifiesto atomico (contabilidad).
    try:
        tmp = manifest_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, manifest_path)
    except OSError as exc:
        report["errors"].append(f"manifest: {exc}")
    return report
